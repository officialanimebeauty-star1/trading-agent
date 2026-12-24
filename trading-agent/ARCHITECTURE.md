# AI Trading Agent: Architecture, Stack, Roadmap and Costs

Status: draft v1, 2026-12-23
Scope: a modular, data-driven trading platform with market analysis, signal generation, paper-first execution, continuous evaluation, a teaching mode and a dashboard.

What this document is: the plan. No code yet. Each phase below ends with a concrete deliverable and an acceptance test, so each module can be built and verified on its own.

---

## 1. Ground rules the system is built on

1. Signals are only emitted when explicit, versioned strategy conditions are met. If conditions are not met, the output is "no setup", not a guess.
2. Paper trading is the default mode and the only mode until the evaluation gates in section 6 are passed.
3. Every number the system shows (win rate, expectancy, drawdown) is computed from recorded trades or recorded signals and their citations, never estimated by an LLM.
4. An LLM may explain, teach and summarize. It never generates the trade decision itself and never edits live strategy parameters. Parameter changes go through backtest, out-of-sample test, paper validation and explicit human approval.
5. Exchange API keys hold trading permission only. Withdrawal permission must be off; the system verifies this on connection and refuses keys that carry it.
6. Risk engine sits between everything and the exchange. No order reaches a broker without passing it.
7. Performance claims are only made from the evaluation report, with the sample size shown.

---

## 2. System architecture

```
                    ┌──────────────────────────────────────────┐
                    │  Data Layer                               │
                    │  exchange WS/REST · broker API · news ·   │
                    │  economic calendar · on-chain (optional)  │
                    └───────────────┬──────────────────────────┘
                                    │ normalized candles, quotes, events
                                    ▼
┌───────────────┐   ┌───────────────────────────┐   ┌──────────────────┐
│ Feature Store │◀──│ Market Intelligence Engine │──▶│ Redis (cache,    │
│ (TimescaleDB) │   │ structure, S/R, S/D zones, │   │ streams, pubsub) │
└───────┬───────┘   │ patterns, indicators, vol, │   └──────────────────┘
        │           │ regime, news sentiment     │
        │           └───────────┬───────────────┘
        ▼                       ▼
┌───────────────────────────┐  ┌──────────────────────────────┐
│ Strategy / Model Layer     │  │ Signal Engine                 │
│ rule strategies per TF     │─▶│ entry/SL/TP1-3, RR, confidence│
│ + ML filter (optional)     │  │ score, rationale, invalidation│
│ versioned configs          │  └────────────┬─────────────────┘
└───────────────────────────┘               │ signal object
                                             ▼
        ┌──────────────────────────────────────────────────────┐
        │ Risk Engine (mandatory gate)                          │
        │ per-trade risk · position sizing · daily loss cap ·   │
        │ drawdown cap · max positions · RR filter ·           │
        │ anti-overtrading · correlation check · kill switch    │
        └───────────────┬──────────────────────────────────────┘
                        ▼
        ┌──────────────────────────────────────────────────────┐
        │ Execution Layer (OMS)                                 │
        │ paper broker · crypto adapter (ccxt) · stock/forex    │
        │ broker adapter · idempotent order ids · SL/TP attach · │
        │ trailing stops · duplicate/conflict guard · reconcile │
        │ modes: manual approval | semi-auto | full auto        │
        └───────────────┬──────────────────────────────────────┘
                        ▼
        ┌──────────────────────────────────────────────────────┐
        │ Records: PostgreSQL (orders, fills, positions,        │
        │ signals, equity curve, decisions, model versions)     │
        └───────────────┬──────────────────────────────────────┘
                        ▼
┌─────────────────────┐   ┌───────────────────────┐   ┌─────────────────┐
│ Evaluation & Learning│  │ API (FastAPI + WS)     │   │ Notifications   │
│ backtests, WFV,      │  │ REST + live stream     │   │ Telegram bot    │
│ metrics, drift,      │  └──────────┬────────────┘   └─────────────────┘
│ review queue         │             ▼
└─────────────────────┘   ┌───────────────────────┐
                          │ Dashboard (Next.js)    │
                          │ mobile responsive      │
                          └───────────────────────┘

┌─────────────────────────────────────────────────────────────┐
│ Teacher / Mentor service (LLM, read-only on records)        │
│ explains signals from their stored rationale, teaches,      │
│ quizzes, builds learning plans, reviews uploaded charts     │
└─────────────────────────────────────────────────────────────┘
```

### Modules and responsibilities

**A. Market data ingestion**
- Connectors: ccxt (crypto, WebSocket + REST), broker APIs for stocks/forex (IBKR, Alpaca, OANDA as adapters, one interface).
- Normalizes everything to OHLCV candles keyed by (symbol, timeframe, ts) plus events: news headlines, economic calendar releases.
- Backfill and gap repair, reconnect with exponential backoff, clock-skew check, staleness watchdog. If data is stale, the system widens the spread assumption, then goes flat on execution.

**B. Market intelligence engine**
- Timeframes: 1m, 5m, 15m, 1H, 4H, 1D.
- Indicators: RSI, MACD, EMA/SMA set, ATR, Bollinger Bands, volume profile.
- Structure: swing highs/lows, trend classification per TF (HH/HL vs LH/LL), support/resistance clustering, supply/demand zones, liquidity pools, FVG/order blocks (optional), candlestick pattern detection (documented list only).
- Regime classifier: trending / ranging / high-volatility, used to gate strategies.
- Fundamental and news: economic calendar (high-impact event flag within N minutes blocks entries), news sentiment scoring, funding rates and open interest for crypto.
- Output: one feature vector per (symbol, timeframe, bar close), stored with the raw inputs so any signal can be reproduced.

**C. Strategy and model layer**
- Strategies are code, not prompts. Each has: entry rules, exit rules, filters, timeframe, symbol whitelist, parameters, version id.
- Start with 2-3 transparent rule strategies (e.g. trend-pullback in an uptrend, range fade at zone edge, breakout with volume confirmation). Each is documented in a spec and testable in isolation.
- ML is a filter, not the driver at first: a tree model (LightGBM) scores a setup's probability given the feature vector; only setups over a threshold pass. Deep learning is added only if it beats the tree model out of sample on the same features.
- Every signal records: strategy id + version, feature snapshot, parameters, model version.

**D. Signal engine**
- Signal object: symbol, direction, entry zone, SL, TP1/TP2/TP3, RR (computed), confidence (from validated historical win rate for that setup type and regime, with sample size), rationale (structured: which conditions fired), invalidation level, expiry.
- Confidence is only shown when the sample size is sufficient; otherwise labelled "insufficient data".
- Duplicate suppression: one active signal per symbol per strategy per direction.

**E. Risk engine (hard gate, runs on every order)**
- Risk per trade % (configurable, default 0.5-1%).
- Position size = (equity * risk%) / stop distance, rounded by lot/min-notional rules.
- Daily loss limit (% of equity), max total drawdown limit, max open positions, max positions per symbol, max trades per day.
- RR filter (reject below configured minimum), volatility filter (skip when ATR is extreme), correlation/spread filter, news blackout.
- Kill switch: manual button, automatic on limit breach, on data staleness, on broker errors.
- Order rate limiter and idempotency keys so retries cannot double-enter.

**F. Execution / OMS**
- Broker abstraction (`Broker` interface: submit, cancel, status, positions, balances). Implementations: `PaperBroker` (fills against live prices with configurable spread/slippage/fees), `CcxtBroker`, broker adapters.
- Attaches SL and TP at entry (OCO where the venue supports it), manages trailing stops on defined rules.
- Reconciliation loop: compares internal state with venue state every N seconds; any mismatch halts new entries and alerts.
- Modes: manual approval (signal → your approve button → order), semi-auto (auto entry within risk limits, manual override window), full auto (paper first; live only after gates).
- Full audit trail: every decision, its inputs and the resulting order in the database.

**G. Evaluation and continuous learning**
- Event-driven backtester with realistic costs: maker/taker fees, spread, slippage model, funding, partial fills, no lookahead (features are computed as of bar close; walk-forward only).
- Metrics: net PnL, win rate, payoff, expectancy, profit factor, Sharpe/Sortino, max drawdown and duration, exposure, trade count, MAE/MFE.
- Walk-forward validation: rolling train/test windows, parameters chosen on train only, scored on unseen test windows. Purged/embargoed splits for ML labels.
- Overfitting guard: parameter sensitivity grid (a parameter set must work across neighbours, not at one lucky point), deflated Sharpe / multiple-testing note in every report, minimum trade counts.
- Live vs backtest drift monitoring: rolling comparison of live expectancy against backtest expectancy; alerts when it diverges beyond a threshold.
- Learning loop: weekly review job ranks strategies by regime, flags weaknesses, proposes changes to the review queue. Nothing changes in live until approved.
- The system only calls an improvement "real" when it survives out-of-sample and paper validation with a stated sample size. Everything else is "noise, not adopted".

**H. Teacher / mentor service**
- Reads stored signal records and explains them in plain language (why entry, why SL there, how TP was set, what invalidates it).
- Curriculum: modules from beginner to advanced (structure, indicators, risk, psychology, order types), quizzes with grading, study plans paced to the user.
- Chart review: user uploads a chart (Telegram photo), the service describes structure, levels and scenarios with explicit uncertainty; it is analysis, not a signal.
- Mistake review: walks through past trades from the journal, naming what rule was broken or followed.
- Runs read-only. It never touches orders.

**I. Dashboard + notifications**
- Next.js + React, Tailwind, lightweight-charts. Mobile-first.
- Pages: overview (equity curve, open positions, PnL today), signals feed with rationale, positions and history, strategy reports, evaluation lab, learning center, system health and alerts, settings (risk limits, modes, symbol lists), audit log.
- Telegram bot: signal alerts with approve/reject buttons (manual mode), fills, risk breaches, daily summary. WebSocket to dashboard for live updates.

**J. Security**
- Exchange keys stored encrypted at rest (libsodium sealed box / KMS), never logged, never sent to the dashboard, no-withdrawal check on entry.
- Auth: email + 2FA (TOTP), session tokens, role single-user by default; all endpoints over HTTPS.
- Secrets in env/secret file outside the repo; audit log of settings changes; dependency scanning in CI.

---

## 3. Technology stack

| Layer | Choice | Why |
|---|---|---|
| Language | Python 3.12, asyncio | ecosystem for data, ML and exchange APIs |
| Data | ccxt, broker SDKs, exchange WebSockets | one interface across venues |
| Storage | PostgreSQL 16 (TimescaleDB optional) + Redis 7 | reliable records, time-series, caching, streams |
| Indicators / features | pandas, numpy, numba for hot loops | standard and testable |
| ML | lightgbm, scikit-learn; torch only if justified | measurable, cheap to train, explainable |
| Backtesting | own event-driven engine + vectorbt for fast sweeps | no lookahead, realistic costs, same code path as live |
| API | FastAPI + WebSockets | typed, async, quick |
| Dashboard | Next.js 15, React, Tailwind, TradingView lightweight-charts | fast, mobile-friendly |
| Notifications | Telegram Bot API | already where the user is |
| Deployment | Docker Compose on a VPS, systemd or compose healthchecks | simple, reproducible, one box is enough for v1 |
| CI / tests | pytest, ruff, mypy, GitHub Actions | guard rails from day one |
| Secrets | age or libsodium sealed box + file perms; env for non-secrets | simple and auditable |

Single VPS is enough to start; the read path and execution path can be separated into two processes (and later two hosts) so a dashboard crash never affects trading.

---

## 4. Roadmap (each phase ships something testable)

**Phase 0: skeleton (foundation)**
- Repo layout, config schema, logging, DB migrations, docker-compose, CI.
- Acceptance: `docker compose up` starts db, redis, api, worker; health endpoint green; tests pass in CI.

**Phase 1: data + storage**
- Exchange connector (crypto first), candle normalization, backfill, gap repair, staleness alert.
- Acceptance: 30 days of 1m candles for 5 symbols stored, verified against venue; reconnect survives a dropped connection in a test.

**Phase 2: intelligence + features**
- Indicator library, structure detection, regime classifier, feature snapshot storage.
- Acceptance: golden-file tests on fixed candle fixtures for each detector; snapshot reproducible from DB.

**Phase 3: strategies + backtester**
- 2-3 rule strategies, event-driven backtester with fees/spread/slippage, metrics module, walk-forward runner.
- Acceptance: identical code path paper vs backtest; a hand-checked trade log matches; metric report for each strategy on 2 years of data.

**Phase 4: signal engine + risk engine**
- Signal objects with full rationale; risk gate with all limits; unit tests for every limit (each breach rejects the order); kill switch.
- Acceptance: property tests on sizing; a simulated limit breach halts trading; no order path bypasses the risk gate (asserted in tests).

**Phase 5: paper execution + OMS + dashboard MVP + Telegram**
- PaperBroker with live prices, OMS with reconciliation, manual-approval mode, dashboard overview and signal feed, Telegram alerts with approve/reject.
- Acceptance: two weeks of unattended paper trading on live data with zero orphan orders, zero duplicate orders, and a written report comparing paper fills to expectations.

**Phase 6: evaluation + learning loop**
- Walk-forward report per strategy, drift monitor, review queue, weekly review automation.
- Acceptance: a full evaluation report on all strategies, with out-of-sample metrics and sample sizes; a simulated parameter change goes through the gate.

**Phase 7: teacher service**
- Signal explanations, curriculum, quizzes, chart upload review, learning plan.
- Acceptance: every stored signal can be explained from its stored rationale; quiz grading works; chart review refusals on non-chart images are handled.

**Phase 8: hardening + live readiness**
- Security docs, threat model, failure-injection tests (API down, WS down, clock skew, broker rejection), backup/restore drill, runbook.
- Acceptance: restore from backup works; a killed worker restarts cleanly; live checklist signed off by the user.

**Phase 9 (optional, user's decision): live execution**
- Small size first (e.g. minimum viable size), full-auto only after paper gates: at least 100 paper trades per strategy, positive expectancy after costs, max drawdown within limit, drift monitor green.
- Acceptance: first 30 days live reviewed against paper expectations.

---

## 5. Cost estimate (run, not build)

| Item | Monthly (USD) |
|---|---|
| VPS 4 vCPU / 8 GB (Hetzner class) | 20-45 |
| Domain + TLS | ~1-2 |
| Market data: crypto (exchange WS, free) | 0 |
| Stocks/forex data feed (if needed) | 0-30 (Alpaca free tier / paid realtime) |
| News + economic calendar API (Finnhub, TradingEconomics, etc.) | 0-50 |
| LLM API for teacher mode (usage-based) | 5-40 depending on use |
| Telegram | 0 |
| Backups / monitoring | 5-10 |
| **Total** | **~35-175 / month** |

Notes: costs scale with number of symbols and data quality. Paper trading costs nothing beyond the above. Trades themselves carry spread, fees and slippage, which the backtester models and the risk engine budgets for. Development effort is the build time here; no cash cost.

---

## 6. Evaluation gates before live money

A strategy is eligible for live only if all are true, measured on out-of-sample data and then paper:
1. At least 2 years (or all available) of historical data across multiple regimes.
2. Out-of-sample expectancy positive after modelled costs.
3. Walk-forward stability: majority of windows positive, no single window dominating.
4. Max drawdown inside the configured limit, max daily loss inside its limit.
5. Parameter sensitivity: neighbours of chosen parameters also work.
6. At least 100 paper trades with live fills, expectancy consistent with backtest within a stated band.
7. Drift monitor shows no divergence beyond threshold.
8. The user reads the report and approves.

Trades that fail a gate are not run live; the report says why.

---

## 7. What is needed from the user to start coding

1. Where the code lives: a GitHub repository (owner/name) or a directory on a paired Mac.
2. Which markets first (crypto is the easiest: free data and APIs; forex and stocks need a broker connection).
3. A broker or exchange account name, when we get to the execution phase (paper needs none).
4. A Telegram bot token if separate notifications are wanted (the current chat can carry alerts too).
5. Risk numbers they are comfortable with (risk per trade %, max daily loss %, max drawdown %).

---

## Part B. Browser-driven platform variant: Olamyad Trade

Added 2026-12-23 after the second brief. The core architecture in Parts A–8 stays; this part adds the platform-specific layer.

### B0. Platform audit first (opening step, before any code)

A public search for "Olamyad Trade" / "Olamyad" finds no website, app store listing, review, licence, API documentation or press coverage anywhere. The only similar name that exists publicly is Olymptrade (an offshore retail platform, VFSC-licensed, proprietary web app, no public trading API for third-party bots). So the first deliverable is not code: it is a platform audit.

Inputs needed: the exact site URL, the app or APK name, and whether the account is a demo or live account.

The audit answers:
1. Does the platform legally exist as a company, who operates it, what licence (if any), what jurisdiction, any regulator warnings or scam reports?
2. Does its terms of service permit browser automation or third-party bots? (Most do not, and ban accounts for it.)
3. Is there an official API or approved integration? (Prefer API over browser in every case.)
4. What order types actually exist: does it support stop loss, take profit, expiry, leverage? Never assume.
5. Is there a demo account to test against?
6. What is the exact login flow (CAPTCHA, email/SMS OTP, 2FA)?

Output: a short written finding per question with sources. If automation is prohibited by the platform's own terms or the platform cannot be verified, the execution module is not built; the alternative offered is the same analysis/signal/teacher system fed by public market data, with the user placing orders manually.

### B0 results (audit run 2026-12-23, https://olymptrade.com/)

- The platform is Olymptrade (not "Olamyad Trade"). Operators: Aollikus Limited, Vanuatu, VFSC financial dealer licence 40131 (checked on the VFSC register Nov 2026); digital-asset accounts via Saledo Global LLC (St Vincent). Offshore licence: no investor compensation scheme; private Financial Commission disputes capped at €20,000.
- Automation: Olymptrade's own help centre says trading robots are allowed unless used to damage the platform or break the honesty principle (Service Agreement clause 8.3). Clause 8.3(b) makes the client liable for damages caused by robotized/automated algorithms that violate integrity/honesty. Clause 2.20 defines "illegal trade" to include sniping around news with special software, arbitration trades, using faster/slower quote feeds, abusing the trade-cancel function, and simultaneous buy+sell on the same or correlated assets. Strategy design must exclude all of these.
- API: no public trading API on the proprietary platform (per broker reviews). Automation route is the browser worker (or MT4 EAs if the account has MT4; sources conflict, verify inside the account).
- Order types: Forex mode has Stop Loss, Take Profit, Stop Out and a leverage multiplier; Fixed Time trades have an expiry. Demo account exists and is free.
- Risk notes from third-party reviews: regulators in Malaysia, India and Brazil have named the brand as unauthorised; Wikilix (Nov 2026) rates it high-risk; complaints about frozen accounts. Mechanical risk is real: an offshore broker with terms that are weighted toward the company.
- Decision: the browser-layer architecture in B1–B6 is allowed to proceed, in Mode 2 (signals only) first, on a demo account, with the prohibited-strategy list encoded in the signal engine as hard filters.

### B1. Dedicated browser worker

- Playwright (Chromium, headless on the server, isolated Docker container, dedicated non-root user).
- Persistent browser profile per account; the session (cookies/local storage) is encrypted at rest, key beside the other secrets. The user's password is never stored, never typed by the system.
- Manual login flow: the dashboard shows a live view of the browser (CDP screencast over the authenticated WebSocket). The user logs in themselves, passing any CAPTCHA/MFA; the worker never touches or bypasses security controls. When the session expires the system pauses and asks for a fresh manual login by notification.
- Data reading prefers structured sources: intercept the platform's own XHR/WebSocket responses (quotes, chart data, balances, positions) over page scraping; DOM parsing second; screenshots only for human review and audit trail, never as the primary data source.
- Reliability: selector health checks on every run (a changed layout raises an alert and halts execution before any order), reconnect logic, watchdog that flags a dead browser within seconds, heartbeat to dashboard/Telegram.
- Isolation: the browser container has no access to the database or other secrets beyond its own session store; all communication through the API layer.

### B2. Execution through the browser (only if B0 clears the platform)

- UI actions are scripted per confirmed flow: login (manual), navigate to asset, set amount, set SL/TP if the platform supports them, confirm.
- Every order is preceded and followed by a read-back: position appears, size and direction match, otherwise stop and alert.
- Idempotency: an order intent id is written to the database before the click; repeating an action after a timeout first checks whether the order already exists.
- Duplicate/conflict guard: one open position per asset unless a strategy explicitly allows more.
- No withdrawal, transfer or deposit path exists in the code at all; the browser worker's actions are an allowlist of named flows (read prices, read account, place trade in the three modes below), nothing generic.

### B3. Access modes (user-controlled switch)

1. ANALYSIS ONLY: analysis and teaching, no orders.
2. SIGNAL MODE: signals only, user executes manually.
3. AUTONOMOUS MODE: executes per pre-approved rules, with optional per-trade confirmation. Default stays Mode 2 until the user flips it and founder/validation gates pass.

Dashboard controls: START AI, PAUSE AI, STOP AI, ENABLE SIGNALS, ENABLE AUTONOMOUS, MANUAL APPROVAL, EMERGENCY STOP (also on the Telegram bot).

### B4. Risk additions for a browser-driven platform

- All Part A risk limits apply, plus: max trades per session, max consecutive losses then cooldown, trading session windows, exponential backoff after platform errors.
- Browser/connection failure rule: new entries halted; existing positions flagged to the user with an alert (the platform, not the agent, holds the position).
- If the platform does not support stop loss or take profit, the risk engine holds a virtual stop and closes the position through the UI when hit, and the plan says so up front: this is slower and less reliable than exchange-side stops, and it caps position size accordingly.
- Emergency stop is a hard flag in the database that every action checks first; it survives restarts.

### B5. Architecture delta (where this plugs into Part A)

```
Dedicated Browser Worker (Playwright, isolated container)
   │  intercepted XHR/WS quotes, account, positions
   ▼
Data Adapter ──▶ Market Intelligence (Part A:B) ──▶ Strategies ──▶ Signal Engine
                                                                    ▼
                                           Risk Engine (Part A:E) ──▶ Execution
                                                                    │
                              Browser Action Runner (allowlisted UI flows) ◀─┘
```

Everything in Part A (storage, backtester since the platform is not backtestable directly, evaluation, teacher, dashboard, Telegram, security) is reused unchanged. Signals are validated on public market data for the same assets (crypto/forex feeds where the asset matches), with the platform's own quotes used for fills and PnL.

### B6. Validation gates specific to this variant

1. Platform audit passed (ToS allows it, or explicit written permission, and platform verifiable).
2. Browser worker reads account and market data accurately for 7 days without execution (read-only mode), compared against the visible UI.
3. Demo account trading for at least 50 trades with zero manual intervention errors, zero duplicate orders.
4. Failure drills: kill the browser, drop the network, expire the session, change a selector deliberately, platform error state; each must halt cleanly without ghost orders.
5. Risk limits tested with deliberate breaches: each blocks.
6. Only then live, at minimum size, Mode 3 with per-trade confirmation for the first 30 trades, reviewed.

### B7. Cost delta

Same VPS class plus 1-2 GB RAM for the browser container; still roughly $35-175/month total. No additional data cost when quotes come from the platform.

### B8. Honest limits for this variant

- If the platform is an unregulated or unknown broker, deposits may not be protected and withdrawal risk sits with the platform, not the code. The audit says what is verifiable.
- Browser automation is brittle by nature: platforms change their UI, and any automatic execution on top of it carries that risk.
- If the platform's terms forbid automation, the correct engineering answer is not to bypass them; the system then runs in signal/analysis mode with manual execution.

---

## 8. Honest limits

- No system guarantees profit. The plan is built so losses stay bounded and claims stay measurable.
- The teacher explains and teaches; it does not know the future and must say so.
- ML only earns its place if it beats simpler baselines out of sample. Otherwise it is removed.
- Live trading can lose money faster than expected during regime changes or venue failures; that is why the risk gate, kill switch and paper-first sequence are non-negotiable parts of the design.
