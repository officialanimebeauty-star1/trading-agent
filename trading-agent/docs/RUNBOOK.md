# Incident runbook

Status: Phase 8. Procedures for the operator of the trading agent (paper by
default). Commands assume the Compose stack from `docs/DEPLOYMENT.md`; for a
local process replace `docker compose exec api ...` with the equivalent local
command. Keep `API_TOKEN` in the shell environment (`export
API_TOKEN=...`) and never paste it into chat or logs.

## Who does what

| Role | Responsibilities |
|---|---|
| **Owner / operator (human)** | Owns the API token, platform account and session; makes every go/no-go decision; engages and releases the kill switch; performs manual platform login; decides when to clear a reconciliation halt; owns the backup/restore drills. |
| **Worker / OMS (automation)** | Runs bar cycles; enforces the risk gate; engages the kill switch automatically on stale data, clock skew, DB failure and broker errors; halts new entries on reconciliation mismatch; writes audit entries and sends notifications. It never closes platform positions automatically on a browser disconnect and never withdraws/transfers funds (no such code exists). |
| **Pally (assistant)** | Helps read status/audit, drafts messages, runs checks when asked. It does not make trading decisions or hold credentials you have not given it. |

Ground rule in every incident: **stop new entries first, investigate second,
resume only after the cause is understood and the state is reconciled.** The
kill switch is a persistent row in `system_state` (id=1) and survives process
restarts.

## 0. Triage: what is the system telling me?

Useful reads (all token-protected):

```bash
curl -s -H "X-API-Token: $API_TOKEN" http://localhost:8000/api/status | jq
curl -s -H "X-API-Token: $API_TOKEN" "http://localhost:8000/api/audit?limit=50" | jq
curl -s -H "X-API-Token: $API_TOKEN" http://localhost:8000/api/orders | jq
curl -s -H "X-API-Token: $API_TOKEN" http://localhost:8000/api/positions | jq
```

Dashboard: `/status` shows kill-switch state/reason, execution mode, live
events, audit tail and the EMERGENCY STOP button; `/positions` and `/orders`
show internal state.

Notification kinds you may see (Telegram/dashboard): `kill_switch`,
`risk_limit_reached`, `order_rejected`, `reconciliation_mismatch`,
`new_signal`, `order_filled`, `position_closed`. Browser worker alerts:
`browser_disconnected`, `browser_unresponsive`, `needs_reauth`,
`selector_health_failed`, `execution_verification_failed`, `session_tampered`,
`entry_blocked`, `flow_rejected`.

Database inspection (read-only):

```bash
docker compose exec -T db psql -U olamyad -d olamyad -c \
  "select id, kill_switch_engaged, kill_switch_reason, kill_switch_engaged_at, active_mode, execution_mode from system_state;"
docker compose exec -T db psql -U olamyad -d olamyad -c \
  "select id, symbol, side, status, broker_order_id, quantity from orders order by id desc limit 20;"
docker compose exec -T db psql -U olamyad -d olamyad -c \
  "select id, symbol, direction, status, quantity, entry_price, realized_pnl from positions order by id desc limit 20;"
docker compose exec -T db psql -U olamyad -d olamyad -c \
  "select ts, category, actor, action, entity_type, entity_id, reason from audit_log order by id desc limit 30;"
```

## 1. Emergency stop / kill switch

**When:** anything looks wrong (runaway entries, unexplained positions, wrong
mode, platform oddity, you simply want it to stop). **Who:** anyone with the
dashboard or API token; the owner releases it.

Engage from the dashboard: `/status` → **EMERGENCY STOP** (two-tap confirm).
Engage from the API:

```bash
curl -s -X POST -H "X-API-Token: $API_TOKEN" -H "Content-Type: application/json" \
  -d '{"engaged": true, "reason": "manual emergency stop"}' \
  http://localhost:8000/api/control/kill-switch | jq
```

This flips the persistent flag, writes `audit_log` (`category=kill_switch`,
`action=engage`) and publishes a `kill_switch` event. Effect:

- every new order intent is rejected by the risk gate with code
  `kill_switch`; `OMS.submit_intent` / `OMS.approve` return `blocked` with
  reason `kill_switch` and mark the order rejected;
- `OMS.emergency_stop(reason)` (used by the control path) also cancels every
  `pending` / `submitted` order and cancels resting broker orders where
  possible (`order_cancelled` audit rows);
- **open positions are not closed automatically.** Existing positions stay on
  the venue/platform; manage them manually (or use the close flow) and check
  the platform UI.

Also pause the run state if you want signals to stop:

```bash
curl -s -X POST -H "X-API-Token: $API_TOKEN" -H "Content-Type: application/json" \
  -d '{"action": "stop"}' http://localhost:8000/api/control/state | jq
```

Verify: `GET /api/status` shows `kill_switch.engaged=true` with your reason;
`GET /api/orders` shows no new `pending`/`submitted` orders; the platform/paper
broker shows no unexpected order.

**Release (owner only, after root cause is fixed and state reconciled):**

```bash
curl -s -X POST -H "X-API-Token: $API_TOKEN" -H "Content-Type: application/json" \
  -d '{"engaged": false, "reason": "root cause fixed; reconciled"}' \
  http://localhost:8000/api/control/kill-switch | jq
```

Then confirm the execution mode is what you expect (`manual_approval` is the
safe default; autonomous requires `explicit: true`):

```bash
curl -s -H "X-API-Token: $API_TOKEN" http://localhost:8000/api/status | jq '.execution_mode'
```

## 2. Reconciliation halt (internal state ≠ venue state)

**Symptom:** `reconciliation_mismatch` notification (critical), or
`GET /api/status` plus OMS state shows `reconciliation_halted`, or order
intents are rejected with reason `reconciliation_halt` /
`orders` rows marked rejected. `OMS.reconcile()` compares open DB positions
and recorded orders with broker positions/orders; any mismatch (missing
position, untracked venue position, symbol/direction/entry-price/quantity
mismatch, missing order, status mismatch) sets the halt and audits
`reconciliation_mismatch`.

**Steps (owner):**

1. Do not clear yet. Engage the kill switch (section 1) as a belt-and-braces
   stop.
2. List both sides:
   - DB: positions/orders queries in section 0;
   - venue: platform UI (Olymptrade positions/orders) for the browser worker,
     or `GET /api/positions`/`/api/orders` for the paper broker.
3. Resolve the real discrepancy by hand:
   - a job/order the DB missed → decide whether to record it or close it on the
     venue;
   - a position closed at the venue but open in DB → reconcile/close the DB
     position through the normal close flow or an operator decision, and note
     what happened;
   - an untracked venue position → decide to close it or adopt it explicitly;
     never leave it unattended.
4. Record the finding: append a note to the incident log (date, cause,
   positions involved, action taken).
5. Clear the halt: `OMS.clear_reconciliation_halt(actor="user", reason=...)`
   (audited as `reconciliation_halt_cleared`). There is no HTTP endpoint for
   this in the current build — run it from a short operator script against the
   same session/OMS, or restart the worker process (the flag is in-memory and
   a fresh OMS starts unhalted). Restarting does **not** clear the persistent
   kill switch; release that separately in section 1 after a re-check.
6. Re-run reconciliation (`oms.reconcile()` / next worker cycle) and confirm
   `ok=True` before releasing the kill switch.

**Paper-mode caveat:** the `PaperBroker` is in-memory. Restarting the worker
loses its open paper positions while the DB keeps them, so the next reconcile
will report them missing at broker. For paper runs, either close paper
positions before restarting or reset/archive the paper DB after a restart.

## 3. Browser disconnected / unresponsive / session expired

**Symptom:** browser worker alerts `browser_disconnected`,
`browser_unresponsive`, `needs_reauth`, `session_tampered`,
`selector_health_failed`.

What the worker already did:

- `browser_disconnected` / `browser_unresponsive`: watchdog moved the
  connection to `HALTED`, emitted one critical alert listing any open
  positions (`positions_held_by="platform"`, `new_entries_halted=true`), and
  blocks every mutating flow through the entry guard until a live heartbeat
  restores `CONNECTED`. It does **not** close positions.
- `needs_reauth`: session expired (or manual login timed out after 300s by
  default). The flow state is `NEEDS_LOGIN`; re-login is manual through the
  dashboard live view — the worker never types credentials or touches
  CAPTCHA/MFA.
- `session_tampered`: the encrypted session file failed authentication (wrong
  key, corrupt/edited file, wrong store id). Nothing was restored. Delete the
  file, check the key file/permissions (0600, outside the repo), then log in
  manually again.
- `selector_health_failed`: a critical selector is missing/renamed — the flow
  halted before any click, zero clicks/fills, no intent recorded. Capture the
  new page structure on a demo login, update `browser/selectors.py` (set
  `verified=True` only after checking), add/adjust tests, redeploy.

**Steps (owner):**

1. Engage the kill switch if it is not already engaged (section 1).
2. Check the browser/worker process and container logs; restart it if it
   crashed.
3. Check positions on the platform UI — they belong to the platform while the
   worker is down. Decide manually whether to close them (especially if a
   stop/expiry is near).
4. For a dead session: open the dashboard live view / worker and log in
   manually, completing CAPTCHA/MFA yourself. Confirm the new encrypted
   session saves and state returns to `ACTIVE`.
5. Re-run the selector health check and one read flow (`read_account`) before
   enabling entries; confirm quotes/positions match the UI.
6. Reconcile (section 2) and release the kill switch only when everything
   matches.

## 4. Margin / risk limit breach

**Symptom:** `risk_limit_reached` notification; `order_intent_rejected` audit
row with one or more codes; dashboard shows rejected intents.

Common rejection codes (`docs/RISK_RULES.md`): `kill_switch`,
`daily_loss_limit`, `max_drawdown`, `max_open_positions`,
`max_positions_per_symbol`, `max_trades_per_day`, `rr_below_min`,
`consecutive_loss_cooldown`, `invalid_stop`, `zero_quantity`,
`below_min_notional`, `non_positive_equity`.

What the gate did: rejected the new entry — no order was sent to the broker.
It does **not** close open positions and it does not persist a hard latch for
daily-loss/drawdown breaches (the kill switch must be engaged for a latch;
automatic kill switch is wired for data-quality/DB/broker failures, not for
loss limits).

**Steps (owner):**

1. Read the rejection payload in `GET /api/audit?action=order_intent_rejected`
   or the notification; note the code(s), symbol and time.
2. Check open positions and equity (`/api/positions`, `/api/equity-curve`).
3. If a daily-loss or drawdown limit was reached (or you are near your own
   tolerance): engage the kill switch (section 1), review the open positions,
   and decide manually whether to close them. Do not "average down" or raise
   limits mid-incident.
4. Find the cause: a single large loss, a run of losses triggering cooldown, a
   sizing/config mistake, stale equity snapshots, or a strategy behaving out
   of its tested regime.
5. Only after review: adjust `RISK__*` settings deliberately (with a note of
   why), restart the worker if config changed, release the kill switch, and
   watch the next cycles in manual approval mode.
6. Record the incident: date, code, positions, decision, config change.

## 5. Broker errors / order rejections

**Symptom:** `order_rejected` notification with `reason=broker_unavailable`
or `broker_rejected`; `broker_error` audit row; kill switch engaged
automatically (for outages); or `reconciliation_mismatch` if the broker died
during reconciliation.

What the code did:

- **Broker outage / unexpected exception** (connection error, timeout,
  unexpected raise on `submit_order`, `get_positions`, `on_candle` or during
  reconciliation): order is rejected and terminal, no ghost order is left
  pending, the kill switch is engaged, `broker_error` is audited and a
  critical `kill_switch` notification is sent. During reconciliation the OMS
  sets `reconciliation_halted` instead and audits `reconciliation_mismatch`.
- **Broker rejection** (`BrokerError`, e.g. invalid order/lot/price): order is
  rejected (`broker_rejected`), audited, notified; the kill switch is not
  engaged for a plain validation rejection.

**Steps (owner):**

1. Confirm the kill switch state (`/api/status`). For an outage it will
   already be engaged; leave it engaged.
2. Check the broker/venue connectivity (for paper: nothing external; for the
   browser path: browser connected? selector healthy? platform reachable?).
3. Verify no ghost orders: `GET /api/orders` (no `submitted`/`pending` orders
   you did not intend), `GET /api/positions` vs platform UI, and run
   reconciliation (section 2). If an order's fate is unknown, treat it as open
   until the venue confirms.
4. For a broker rejection: read the detail in the audit payload, fix the
   cause (price feed, lot step/min notional, symbol, stop/target side), and
   retry through the normal signal/intent flow — never hand-insert an order
   row.
5. Restart/repair the worker if needed, confirm the next cycle completes
   cleanly in logs, then release the kill switch (section 1) and watch the
   first few orders in manual approval mode.

## 6. Stale data / clock skew / database failure halts

**Symptom:** `data_quality_halt` or `db_error_halt` audit row, kill switch
engaged with reason `stale_data`, `clock_skew` or `db_error`, critical
`kill_switch` notification, bar cycle result `halted=true`.

What the pipeline did: halted the cycle before evaluation/orders, engaged the
kill switch, wrote the audit row; on a DB error it rolled the transaction back
so no partial candles/features/signals/orders/fills/positions were committed.

**Steps:**

- Stale data (`stale_data`): check the market-data provider/feed and the
  worker clock (`date -u`, NTP). The latest closed bar was more than
  `max_data_age_bars` (default 2) bar durations old. Fix the feed/clock,
  confirm a fresh bar processes, then release the kill switch.
- Clock skew (`clock_skew`): a candle timestamped inside the next bar window
  after the worker clock. Sync the host clock (NTP), verify the provider's
  timestamps, then release the switch.
- DB failure (`db_error`): check Postgres health/logs/disk, run `alembic
  current`, verify connectivity and that no partial rows remain (they were
  rolled back). Restart the worker if needed; confirm a cycle commits, then
  release the switch.

## 7. Telegram / notifications not arriving

- Verify `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` are set in the worker
  environment (Compose passes only the listed env vars by default — see
  `docs/DEPLOYMENT.md`).
- `default_notifier()` returns `None` silently if either is missing, so the
  worker runs without notifications. Check worker logs for send errors.
- Until notifications are fixed, monitor via `/api/status`, `/api/audit` and
  the dashboard; consider running in manual approval mode.

## 8. After any incident

- Write a short incident note: what happened, what the system did
  automatically, what you did, root cause, follow-up fix and test.
- If a failure drill in `docs/BROWSER_WORKER.md` or `tests/test_failure_drills.py`
  did not behave as documented, add a regression test before resuming.
- Re-run `python3 scripts/report.py` and confirm the suite is green; review
  backups if any repair touched the database.
