# Browser worker (ARCHITECTURE.md Part B)

Status: Phase 9 / Part B code layer built and tested against a fake driver only.
No real browser was launched and no real Olymptrade page or API response was
inspected while building this layer. Everything marked **UNVERIFIED** below
must be confirmed against a logged-in demo account before any live use, and
B0/B6 gates still apply: Mode 2 (signals only), demo account, minimum size,
per-trade confirmation first.

Module map (`src/olamyad_agent/browser/`):

| Module | Responsibility |
|---|---|
| `driver.py` | `BrowserDriver` protocol, `FakeDriver`, `PlaywrightDriver` (lazy Playwright import), `NetworkCapture`, `ElementInfo`, `FakeClock` |
| `session_store.py` | encrypted at-rest cookie / storage-state store, key loading, state schema validation |
| `login_flow.py` | manual login orchestration and re-auth state machine |
| `selectors.py` | named selector map + `run_healthcheck` + `SelectorHealthError` |
| `quote_adapter.py` | canonical `Quote` / `Balance` / `Position` / `AccountSnapshot` / `Candle` from network captures, DOM fallback |
| `actions.py` | allowlisted UI flows (`place_order`, `close_position`, `read_account`, `read_quotes`), intent journal, read-back verification |
| `status.py` | connection state machine, heartbeat watchdog, `BrowserAlert` objects |

## How the worker runs

One browser worker process per account, in its own container (Playwright
Chromium, headless, non-root user, persistent profile directory mounted from an
encrypted volume). It has no database credentials and no exchange keys; the
only secret it can read is its own session key. All communication with the
rest of the system goes through the API layer.

Typical startup sequence:

1. Load the session key (`OLAMYAD_SESSION_KEY_FILE` -> a 0600 file outside the
   repo, or `OLAMYAD_SESSION_KEY` base64url/hex). Refuses key paths inside the
   repository and refuses loose file permissions.
2. `driver = PlaywrightDriver(); driver.launch(profile_dir)` (persistent
   Chromium profile; the profile directory itself is ephemeral / tmpfs so the
   decrypted session only lives inside the browser process).
3. Restore cookies/storage state: `store = open_session_store(path)` and
   `driver.set_storage_state(store.load())` if the store exists. A tampered or
   undecryptable file raises `SessionTamperedError` -> `session_tampered`
   alert; nothing is restored.
4. `LoginFlow(driver, default_login_config(url), alert_sink=..., session_storage=store).ensure_session()`.
   If already authenticated this is a no-op; otherwise the manual login flow
   below runs and the fresh state is saved encrypted on success.
5. `ActionRunner(driver, adapter=QuoteAdapter(), journal=..., limits=ActionLimits(...), alert_sink=..., entry_guard=guard)`
   where `guard` checks (in this order, before any mutating flow): the
   emergency-stop / kill-switch flag and
   `ConnectionWatchdog.require_entries_allowed()`.
6. Loop: heartbeat + `driver.health_check()` -> `watchdog.evaluate(alive=..., open_positions=...)`;
   read quotes/account through the allowlisted read flows; hand data to the
   quote adapter consumers; place/close trades only through `runner.execute(...)`.
   While the connection is not `CONNECTED` every mutating flow raises
   `ActionBlockedError` before touching the page.

Layer contract:

* Only `driver.py` knows about Playwright. Everything else depends on the
  `BrowserDriver` protocol and runs in tests with `FakeDriver` (no network, no
  Playwright, deterministic `FakeClock`).
* No module in this package imports a database, an exchange SDK or the
  network. `PlaywrightDriver` is the only place that touches a real browser.
* Quotes, balance and positions come from captured XHR / WebSocket JSON
  payloads first; DOM parsing is the fallback; screenshots are for human
  review and audit, never the data source.

## Security model

* **No credentials are ever stored, accepted or typed.** The session store
  schema accepts only `{"cookies": [...], "origins": [...]}` (Playwright
  storage-state shape). Any other top-level key, any cookie/origin field
  outside the allowlist, and any name containing `password`, `passwd`, `pwd`,
  `passphrase`, `card_number`, `cvv`, `pin_code`, `security_answer` is
  rejected with `SessionStateError` (rejected, never silently dropped). Unit
  tests introspect every function in `session_store.py` and `login_flow.py`
  and fail if one gains a password-like parameter or name.
* **Session encryption at rest.** The envelope is JSON
  `{"v": 1, "alg": ..., "blob": base64}` written with mode 0600 via a temp
  file + `os.replace`.
  * Preferred backend (`cryptography` present): sealed-box style construction
    - fresh ephemeral X25519 key per save, ECDH with the static recipient key,
    HKDF-SHA256, ChaCha20-Poly1305; blob = `ephemeral_pub(32) || nonce(12) ||
    ciphertext+tag`; the ephemeral public key is bound as associated data.
    Same shape as libsodium `crypto_box_seal`, **not** byte-compatible with it.
  * Fallback (no `cryptography`): stdlib AEAD built from `hashlib`/`hmac`:
    HKDF-SHA256 derives separate enc/mac keys; keystream
    `HMAC-SHA256(enc_key, nonce || counter_be32)` XORed with the plaintext;
    tag `HMAC-SHA256(mac_key, aad || nonce || ciphertext)`, verified in
    constant time before decrypting (encrypt-then-MAC). Python's stdlib has no
    AES, so this fallback is **not** AES-GCM and the envelope records the
    algorithm id (`x25519-hkdf-sha256-chacha20poly1305` vs
    `hkdf-sha256-hmac-sha256-ctr-etm`) so a backend mismatch fails loudly.
  * Associated data binds the store id (`olamyad-browser-session:<store_id>`),
    so a session file copied to another store id/account fails authentication.
  * Tampering with the ciphertext, header version, algorithm or base64 fails
    with `SessionTamperedError` (or `SessionStoreError` on an algorithm
    mismatch); the wrong key fails authentication. Tests also assert the raw
    file never contains the cookie value, localStorage value, cookie names or
    the platform domain.
* **Key handling.** 32 random bytes. `OLAMYAD_SESSION_KEY_FILE` points at a
  0600 file outside the repo (created with `O_EXCL` + 0600 if missing);
  `OLAMYAD_SESSION_KEY` holds base64url/hex. Paths inside the repository and
  group/world-readable key files are refused.
* **Manual login only.** `LoginFlow` navigates to the login URL, polls for a
  visible authenticated marker and nothing else. It never calls `fill`, never
  clicks, never inspects CAPTCHA/MFA widgets beyond reporting their presence.
  Tests assert the fake browser saw zero `fill`/`click` calls across login and
  that the source contains no credential-entry calls.
* **Allowlisted flows only.** `FLOW_REGISTRY` contains exactly `place_order`,
  `close_position`, `read_account`, `read_quotes`; anything else raises
  `FlowNotAllowedError` before touching the page. There is no withdrawal,
  transfer or deposit function, selector or flow anywhere in the code (tests
  assert this by introspection and by scanning the selector registry).
* **Hard limits in code.** `ActionLimits` caps stake size
  (`min_amount`/`max_amount`, default 1-100, decimal places), allowed expiry
  values, positions per symbol (default 1) and total open positions. These
  apply regardless of what a caller or strategy asks for.
* **Idempotency + read-back.** See below. The browser never clicks an order
  button without a recorded intent id and never reports success without
  confirming the resulting position.
* **No free-form JS or navigation.** The driver exposes only named operations
  (open URL, query/click/fill by selector, cookies/storage, network capture,
  screenshot). There is no `evaluate(...)` or arbitrary script call on the
  protocol the flows use.

## Manual login flow

State machine (`AuthState`):

```
NEEDS_LOGIN --(login page opened)--> WAITING_FOR_HUMAN --(marker visible)--> ACTIVE
ACTIVE --(marker missing / session lost)--> NEEDS_LOGIN
WAITING_FOR_HUMAN --(timeout)--> NEEDS_LOGIN   (+ needs_reauth alert)
```

1. `LoginFlow.ensure_session()` / `wait_for_human_login()` checks the
   authenticated markers (`account.balance`, `account.user_menu` by default).
   If one is visible and the driver is alive, the state becomes `ACTIVE`.
2. Otherwise the driver opens the login URL and the state becomes
   `WAITING_FOR_HUMAN`. The dashboard shows the live browser view (B1 CDP
   screencast over the authenticated WebSocket) and the human logs in
   themselves, solving any CAPTCHA / MFA.
3. Every `poll_interval_s` (default 2 s) the flow re-checks the markers. When
   one is visible: state -> `ACTIVE`, the storage state is encrypted and saved
   through the injected `SessionStore`, and `LoginResult(status="authenticated")`
   is returned.
4. If `timeout_s` (default 300 s) passes first: state -> `NEEDS_LOGIN`, a
   `BrowserAlert(kind="needs_reauth", severity="warning")` is emitted (and
   returned on `LoginResult.alert`), and the caller pauses trading. If a
   CAPTCHA widget is on the page, `LoginResult.human_action_required` is
   `"captcha"` so the dashboard can say so; the flow still does nothing but
   wait.
5. Mid-run expiry: a flow that finds the session gone calls
   `require_authenticated()` (raises `ReauthRequiredError` carrying the alert)
   or `mark_session_lost(reason)` (`ACTIVE -> NEEDS_LOGIN`, one alert; repeated
   calls are quiet). The next `wait_for_human_login()` repeats step 2-3.

## Action flows

Every flow starts with `run_healthcheck` over the selectors it needs; a
missing critical selector raises `SelectorHealthError`, emits a
`selector_health_failed` alert and halts before any click.

`place_order(symbol, direction, amount, expiry_s=None, stop_loss=None,
take_profit=None, intent_id=None)`:

1. validate arguments (`InvalidFlowArgsError`: symbol pattern, `direction`
   `up`/`down` (mapped to `Direction.LONG`/`SHORT`), amount bounds and decimals,
   expiry allowlist, positive SL/TP, safe intent id);
2. run the entry guard (kill switch / connection state) -> `ActionBlockedError`;
3. selector health pre-check;
4. if the intent id is already in the journal:
   * `verified` -> return the stored result with `duplicate=True`, no click;
   * `recorded`/`unverified` -> re-check open positions for a match
     (symbol, direction, size) over the settle window (`settle_timeout_s`,
     default = `verification_timeout_s`). Found -> mark verified, return
     `duplicate=True`, no click. Not found after the window -> retry once;
5. read baseline positions; conflict guard (default one open position per
   symbol, optional total cap);
6. UI steps: open asset picker, wait for and click the asset option, fill the
   amount, optionally click expiry and pick it, optionally fill SL/TP (missing
   SL/TP field when a value was supplied -> `FlowStepError` before any order
   click);
7. **write the intent record (`recorded`) to the journal, then click UP/DOWN**;
8. read-back: poll open positions (fresh captures since the click, else DOM)
   until a new position (id not in the baseline) matches symbol, direction and
   size. Success -> journal `verified`, `FlowResult(verified=True)`. Timeout or
   ambiguous click error -> journal `unverified`, emit
   `execution_verification_failed` alert with the intent id, raise
   `ExecutionVerificationError`.

The journal (`IntentJournal` protocol) is in-memory (`InMemoryIntentJournal`)
for tests or append-only JSON-lines (`FileIntentJournal`, fsynced per write,
last line per intent wins on reload) for a standalone worker. In the deployed
stack the same interface is backed by the `orders` + `audit_log` tables
through the API layer. A verified intent survives a worker restart and a retry
with the same id neither clicks nor creates a second order.

`close_position(position_id, intent_id=None)`: same guard/pre-check/journal
sequence; renders the close button selector for the validated id, clicks it,
and polls until the position id disappears from open positions. A timeout
marks the intent `unverified` and raises `ExecutionVerificationError`; a retry
first checks whether the position is already gone.

`read_account()` / `read_quotes(symbols=None)`: pre-check selectors, read from
network captures first then DOM, return canonical dicts in `FlowResult.data`;
no journal entry, no click. Missing data raises `DataReadError`.

## Connection watchdog and alerts

`ConnectionWatchdog(heartbeat_interval_s=5, missed_heartbeats=3, alert_sink=...)`
states: `DISCONNECTED -> CONNECTED -> HALTED -> CONNECTED` (plus clean
`close()` -> `DISCONNECTED`).

* `evaluate(alive=driver.health_check().alive, open_positions=...)` or
  `record_heartbeat()`: alive -> `CONNECTED`.
* alive=False while `CONNECTED` -> `HALTED` + one critical
  `browser_disconnected` alert (`new_entries_halted=True`, open positions
  listed, `positions_held_by="platform"`). Repeated failures are quiet.
* no heartbeat for `heartbeat_interval_s * missed_heartbeats` ->
  `HALTED` + `browser_unresponsive` alert.
* `HALTED`: `entries_allowed=False`, `require_entries_allowed()` raises
  `EntriesHaltedError` (used as the runner's `entry_guard`), new entries are
  blocked. Positions stay where they are (on the platform); the worker does
  not try to close them automatically; the alert flags them to the user.
* the next live heartbeat/health check returns to `CONNECTED` and re-enables
  entries (the guard passes again).

Alert object: `BrowserAlert(kind, message, severity, payload, ts)` with
`kind` in `needs_reauth`, `browser_disconnected`, `browser_unresponsive`,
`selector_health_failed`, `execution_verification_failed`,
`session_tampered`, `entry_blocked`, `flow_rejected`. `AlertSink.emit(alert)`
is the integration point the API/Telegram layer implements.

## Tests

`tests/test_browser_*.py` (7 files, 238 tests) run against `FakeDriver` +
`FakeClock`; no Playwright, network or real browser. Sample payloads live in
`tests/fixtures/browser/` and are **synthetic test data** (hand-written, not
captured from Olymptrade, not real market data; see that folder's README).
The full suite (820 tests at Phase 8, including 25 failure-drill tests in
`tests/test_failure_drills.py`) passes.

## Failure drills checklist (B6 gate 4)

Run each drill on the demo account with the worker in signal/read-only or
minimum size, and confirm the stated outcome before ticking it off:

- [ ] **Kill Chromium** (kill the browser process): `health_check()` reports
      dead, watchdog -> `HALTED`, one `browser_disconnected` alert listing open
      positions, next `place_order` raises `ActionBlockedError`, no click.
- [ ] **Drop the network** (iptables / container network off): health check
      fails or heartbeats stop; watchdog halts within
      `heartbeat_interval_s * missed_heartbeats`; no ghost order appears on the
      platform after reconnect; reconciliation shows the same positions.
- [ ] **Expire the session** (log out from another tab / clear cookies):
      `require_authenticated()` -> `NEEDS_LOGIN` + `needs_reauth` alert;
      flows stop; live view lets the human log in; state returns to `ACTIVE`;
      the new session file decrypts and loads.
- [ ] **Change a selector deliberately** (rename one critical `data-testid`
      in the page or registry): `run_healthcheck` raises
      `SelectorHealthError`, `selector_health_failed` alert, zero clicks/fills,
      journal has no new intent.
- [ ] **Platform error state** (force an error toast / reject an order): no
      position appears -> read-back timeout -> `ExecutionVerificationError`,
      intent `unverified`, alert with intent id; retry finds nothing and
      re-clicks at most once after a full re-check window; no duplicate
      position.
- [ ] **Kill the worker mid-flow** after the intent is written and before the
      click is confirmed: restart with the same journal, retry with the same
      intent id; if the order had landed it is returned as a duplicate with no
      click; otherwise at most one new click.
- [ ] **Corrupt the session file** (flip one byte): `load()` raises
      `SessionTamperedError`, no cookies restored, `session_tampered` path
      taken, manual login required.
- [ ] **Slow read-back** (delay the positions update past the verification
      timeout): intent goes `unverified`; a later retry finds the late position
      and does not duplicate.
- [ ] **Emergency stop** (kill-switch flag set): guard blocks every mutating
      flow with `ActionBlockedError` before any click.
- [ ] **Playwright adapter smoke test in the container** (untested in the
      build sandbox): launch persistent profile, open the login page, capture
      a JSON XHR and a WebSocket frame, screenshot, save + restore storage
      state, close cleanly, relaunch on the same profile.

## What must be verified against the real platform before use

Terms compliance and account risk (B0, still binding):

- [ ] Olymptrade's Service Agreement / help centre in the account's own
      jurisdiction still permits trading robots used without damaging the
      platform or breaking the honesty principle (clause 8.3 as read on
      2026-12-23); keep the prohibited-strategy filters (clause 2.20: no news
      sniping, no arbitration trades, no faster/slower feeds, no cancel abuse,
      no simultaneous buy+sell on the same/correlated asset) active in the
      signal engine.
- [ ] Confirm the account is the **demo** account (`account.mode_badge`) for
      all B6 validation; confirm demo/live separation before any live flip.
- [ ] Re-check the licence/operator status notes from the B0 audit; do not
      deposit money that must be recoverable.

Selectors and data shapes (**every entry is UNVERIFIED**, `SelectorSpec.verified
is False`, `REGISTRY_VERSION = "2026-12-23.unverified-placeholders"`):

- [ ] Replace every CSS in `selectors.py` with values captured from a
      logged-in demo account: login page/form markers, authenticated markers
      (`account.balance`, `account.user_menu`), account mode badge, order
      ticket (asset selector + asset option `data-symbol` format, amount
      input, expiry selector + option, SL/TP inputs, UP/DOWN buttons),
      positions panel / row attributes / empty state, per-position close
      button (including any confirmation dialog the UI shows after close),
      watchlist + quote row attributes. Set `verified=True` only when checked.
- [ ] Confirm the `data-symbol` attribute format used by the asset picker
      (the code renders the normalized symbol, e.g. `EURUSD`; change
      `normalize_symbol` usage if the UI expects `EUR/USD`).
- [ ] Check whether placing an order needs a confirmation button after
      UP/DOWN; if it does, add it to the flow before any order click and
      re-run the action tests.
- [ ] Capture the real XHR / WebSocket payloads for quotes (REST and stream),
      account/balance, positions and candles; replace the synthetic endpoint
      patterns in `DEFAULT_ENDPOINTS` and the parser field aliases in
      `quote_adapter.py`; mark `EndpointSpec.verified=True`; confirm whether
      positions payloads are full snapshots (the read-back logic assumes a
      full snapshot per payload; if they are deltas, the adapter needs a
      merge step).
- [ ] Confirm the platform's displayed precision for stake amount and
      decimals; set `ActionLimits.min_amount/max_amount/amount_decimals` and
      `allowed_expiries` from the demo ticket.
- [ ] Confirm whether the platform supports stop loss / take profit on the
      account type in use (Forex vs Fixed Time) and which UI fields belong to
      which mode; if SL/TP are unsupported, keep the virtual-stop plan from
      B4 and cap size accordingly.
- [ ] Run 7 days read-only against the live UI and compare quotes, balance
      and positions from `quote_adapter` with what the page shows (B6 gate 2).
- [ ] Only after gates 1-6: minimum size, Mode 3, per-trade confirmation for
      the first 30 live trades.
