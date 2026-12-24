# Risk rules (Phase 1 implementation of ARCHITECTURE.md A:E / B4)

`RiskEngine.evaluate(OrderRequest, AccountState) -> RiskDecision` is the only entry point.
It is pure: no I/O, all inputs explicit. `approved` is true only when every check passes.
Rejected decisions always report `quantity=0` and every rejection code that fired.

## Checks in order

1. **Kill switch** (`kill_switch_engaged`) — blocks all new entries. Persisted in `system_state`
   (id=1) via `risk/kill_switch.py`, with `audit_log` entries on engage/disengage.
2. **Position sizing** — `quantity = floor_to_lot_step(equity * risk_pct / |entry - stop|)`.
   Also validates stop side (long stop < entry, short stop > entry), positive equity, non-zero
   quantity, and min notional. Rounding is always down so realized risk never exceeds budget.
3. **RR filter** — computed against TP1: `|tp1 - entry| / |entry - stop|`, rejected below `min_rr`.
4. **Daily loss cap** — `(day_start_equity - equity) / day_start_equity` ≥ `max_daily_loss_pct`.
5. **Max drawdown** — `(peak_equity - equity) / peak_equity` ≥ `max_drawdown_pct`.
6. **Max open positions** — count of open positions ≥ limit.
7. **Max positions per symbol** — open positions for the requested symbol ≥ limit.
8. **Max trades per day** — trades closed/opened today ≥ limit.
9. **Consecutive-loss cooldown** — consecutive losses ≥ threshold and `now < last_loss_at + cooldown`.

All breaches are collected (no early exit besides sizing short-circuits), so one call gives the
full reason set for the audit log.

## Deferred to later phases (documented gaps)

- ATR/volatility filter, spread filter, correlation filter, news blackout — need feature and
  calendar inputs (Phase 2/4).
- Max trades per session and trading session windows — platform-specific config (Phase 5).
- Automatic kill-switch engagement is wired for stale data / clock skew / DB failure
  (`worker/pipeline.py`) and broker outages/rejections at the OMS boundary (`execution/oms.py`);
  daily-loss and drawdown breaches still only reject the new entry — the operator engages the
  kill switch manually (`docs/RUNBOOK.md`).
- Browser/connection failure halts are implemented in the browser worker watchdog
  (`browser/status.py`, `ConnectionWatchdog`) and block mutating flows through the entry guard.
