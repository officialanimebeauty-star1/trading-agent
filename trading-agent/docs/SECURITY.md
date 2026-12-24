# Security model and threat model (Phase 8)

Status: written 2026-12-23 as part of Phase 8 hardening. It describes the code
as built in this repository. Where a control is partial or absent, that is
stated in **Honest limits** and **What is NOT protected** instead of being
glossed over. No security review by an external auditor has been done.

Scope: the API, worker, dashboard, database and the Olymptrade browser worker
layer. The system runs paper-only by default; no exchange API keys exist in
the codebase yet.

## 1. Assets and what an attacker would want

| Asset | Where it lives | Impact if lost |
|---|---|---|
| Platform session (cookies / localStorage of the Olymptrade browser worker) | encrypted file via `browser/session_store.py`, key in a 0600 file or env | account takeover on the platform (demo now, real if live) |
| API token (`API_TOKEN`) | environment / `.env`, dashboard `localStorage` | read all trading data, approve/reject orders, flip modes, engage/release kill switch |
| Telegram bot token and chat id | environment | send messages to the owner's chat, read bot updates |
| Trading database (signals, orders, positions, audit log, equity) | PostgreSQL | tampering with records, falsifying performance, hiding activity |
| Exchange/broker API keys (future Phase 5 exchange path) | not implemented yet; plan: encrypted outside the repo | trading on the account; withdrawal must be impossible by policy |
| Session encryption key (`OLAMYAD_SESSION_KEY_FILE` / `OLAMYAD_SESSION_KEY`) | host filesystem (0600) or env | decrypt the stored browser session |

## 2. Threat model

In scope threats:

1. **Someone on the network** reaching the API or dashboard without the token:
   every `/api/*` route and `/ws` requires the static bearer token; empty
   token fails closed (`api/routes.py`, `api/app.py`). `/health` is public by
   design and exposes only status/version/env/mode.
2. **A stolen database dump**: no passwords are stored (manual login only);
   the browser session is encrypted at rest; the DB contains trading records
   and audit rows but no session cookies or API credentials. API token is not
   stored in the DB.
3. **A tampered or stolen session file**: envelope is authenticated (AEAD);
   wrong key, flipped ciphertext byte, changed header/algorithm, or moving a
   file to another store id all fail loudly (`SessionTamperedError` /
   `SessionStoreError`). Nothing is restored on failure; manual login is
   required.
4. **A malicious/buggy browser page or driver crashing mid-flow**: allowlisted
   flows only, selector pre-check before every flow, intent journal written
   before the order click, read-back verification after it, conflict guard,
   watchdog halts entries on a dead browser, and every failure raises an alert
   instead of clicking blindly (`browser/actions.py`, `browser/status.py`).
5. **A broker/venue outage or rejection**: order is rejected/terminal, no ghost
   order is left pending, and broker outages engage the kill switch with an
   audit entry (tests/test_failure_drills.py).
6. **Stale data or clock skew**: the bar-close pipeline halts entries, engages
   the kill switch and writes an audit entry (`worker/pipeline.py`,
   `stale_data` / `clock_skew`); stale reference data is also covered by
   `data/gaps.py:is_stale` used in storage reads.
7. **A database error mid-cycle**: the transaction is rolled back, no partial
   orders/signals/fills are committed, the kill switch is engaged and a
   `db_error_halt` audit entry is written.
8. **Accidental credential leakage via logs**: the logging formatter has a
   fixed extra-field allowlist (event, symbol, timeframe, venue, signal_id,
   order_id, mode, rejection_codes) and does not dump request bodies or headers
   (`logging_config.py`). Login flow never logs form values because it never
   reads them.

Out of scope / accepted risks: see section 8.

## 3. Credential handling

### Platform login (browser worker)

- **No password is stored, accepted, typed or sent anywhere.** The session
  store validates that its input is exactly Playwright's storage-state shape
  (`{"cookies": [...], "origins": [...]}`). Unknown fields, credential-named
  fields (password/passwd/pwd/passphrase/card_number/cvv/pin_code/
  security_answer) and credential-named cookies/localStorage items are
  rejected with `SessionStateError` — rejected, never silently dropped
  (`browser/session_store.py`, unit-tested by introspection over
  `session_store.py` and `login_flow.py`).
- **Manual login only.** `LoginFlow` opens the login URL, polls for a visible
  authenticated marker and waits; it never calls `fill` or `click`, never
  solves CAPTCHA/MFA, and reports CAPTCHA presence for the human
  (`browser/login_flow.py`). Session expiry moves to `NEEDS_LOGIN` with a
  `needs_reauth` alert.
- **Session encryption at rest.** See section 4.
- **Key handling.** 32 random bytes (`os.urandom`). `OLAMYAD_SESSION_KEY_FILE`
  points to a 0600 file outside the repository (refused if inside the repo or
  group/world-readable, created with `O_EXCL` + 0600). `OLAMYAD_SESSION_KEY`
  holds base64url/hex. The key is never committed; `.gitignore` excludes
  `.env`.

### API token

- One static shared token (`API_TOKEN`). Accepted as `X-API-Token` header,
  `Authorization: Bearer <token>`, or `?token=` for the WebSocket. Compared
  with `secrets.compare_digest` (constant-time). Empty or unset token returns
  401 for every protected route and closes the WebSocket with code 1008
  (fail closed). The dashboard stores the token in browser `localStorage`.
- There is **no** per-user identity, role model, token expiry, rotation
  mechanism or rate limiting; see honest limits.

### Exchange keys (future path)

- The browser-driven Olymptrade path uses **no exchange keys at all**. The
  browser worker has no database credentials and no exchange keys; its only
  secret is its own session key.
- Policy from `ARCHITECTURE.md` ground rule 5: exchange keys (when the ccxt
  path is enabled) may hold **trading permission only**; withdrawal
  permission must be off, and the connection step must verify permissions and
  refuse keys that carry withdrawal. That check is not implemented yet
  because no live exchange connector is wired in this repo. Do not add live
  keys until it exists. Store keys encrypted outside the repository, never in
  `.env` committed, never in logs.

## 4. Encryption primitives and their honest limits

Session envelope: JSON `{"v": 1, "alg": ..., "blob": base64}` written to a
temp file with `fchmod 0600`, `fsync`, then atomic `os.replace`; file mode
0600. Associated data binds the store id
(`olamyad-browser-session:<store_id>`), so copying a file to another store id
fails authentication.

Two backends, recorded in the envelope `alg` field:

1. **`x25519-hkdf-sha256-chacha20poly1305`** — used when the `cryptography`
   package is installed (`SealedBoxCipher`). Fresh ephemeral X25519 key per
   save; ECDH with the static 32-byte key; HKDF-SHA256; ChaCha20-Poly1305;
   blob = `ephemeral_pub(32) || nonce(12) || ciphertext+tag`; ephemeral public
   key bound as AAD. This is **sealed-box shaped, not byte-compatible with
   libsodium `crypto_box_seal`**.
2. **`hkdf-sha256-hmac-sha256-ctr-etm`** — stdlib fallback when
   `cryptography` is absent (`HmacAeadCipher`). HKDF-SHA256 derives separate
   encryption and MAC keys; keystream is `HMAC-SHA256(enc_key, nonce ||
   counter_be32)` XORed with plaintext; tag is HMAC-SHA256 over aad, nonce and
   ciphertext, verified in constant time **before** decryption
   (encrypt-then-MAC). This is **not AES-GCM** and Python's stdlib has no AES.

Honest limits of these primitives:

- The fallback construction is a bespoke hybrid using stdlib primitives; it is
  tested against tampering and wrong keys but has not been externally
  cryptanalysed. Install `cryptography` in production to use the X25519 +
  ChaCha20-Poly1305 path. Both backends are unit-tested explicitly; the test
  environment for the Phase 8 report had `cryptography` 49.0.0 installed, so
  the default backend there was `SealedBoxCipher` (the fallback is still
  exercised directly by its tests).
- Algorithm mismatch between stored file and configured store raises
  `SessionStoreError` rather than silently decrypting with the other backend;
  migration between backends means re-login and re-save.
- Encryption protects the file at rest. It does **not** protect a process that
  can read the key file/env, memory, or the live browser profile while the
  worker runs; the profile directory is intended to be ephemeral/tmpfs.
- Key rotation is manual (replace key file/env and re-login). There is no
  re-encryption tool, no HSM/KMS integration and no key derivation from a
  passphrase.
- There is no forward secrecy across saves beyond the fresh ephemeral key
  per save; compromise of the long-term key decrypts every stored session
  file for that store id.
- Nonce/randomness comes from `os.urandom`; no custom RNG.

## 5. API authentication details

| Surface | Auth | Notes |
|---|---|---|
| `GET /health` | none | returns status, version, env, mode; must not leak token or config |
| `/api/status`, `/api/signals*`, `/api/positions`, `/api/orders*`, `/api/equity-curve`, `/api/strategies/performance`, `/api/audit` | `X-API-Token` or `Authorization: Bearer` | 401 without valid token |
| `/api/control/*` (`mode`, `kill-switch`, `state`, `orders/{id}/approve`, `orders/{id}/reject`) | same | every action writes `audit_log` |
| `WS /ws` | `?token=`, `X-API-Token` or Bearer | closes 1008 on mismatch; 30s heartbeat |
| FastAPI auto docs (`/docs`, `/redoc`, `/openapi.json`) | **none** | FastAPI default; see what is NOT protected |

CORS allows only `http://localhost:3000` and `http://127.0.0.1:3000` with
credentials off (`api/app.py`). Change it explicitly if the dashboard is
served from another origin.

## 6. Dependency and secret hygiene

- No secrets in the repository; only `.env.example` with placeholders.
  `.gitignore` excludes `.env` and local session/key files.
- Dependencies are declared in `pyproject.toml` with optional extras
  (`postgres`, `redis`, `market-data`, `dev`). The runtime image installs only
  `.[postgres]`; ccxt and Playwright are optional and imported lazily.
- CI (`.github/workflows/ci.yml`) runs `ruff check src tests`, `mypy src` and
  `pytest` on push/PR. The sandbox build had no network, so dependency
  pinning is by minimum version range, not a lock file — generate and commit a
  lock/hash file before production deployment.
- The Dockerfile runs as a non-root user (`appuser`), `PIP_NO_CACHE_DIR=1`,
  and copies only the needed files. No secrets are baked into the image.
- The browser worker should run as its own container/user with no DB
  credentials and only its session key mounted (see `docs/BROWSER_WORKER.md`).

## 7. Audit log

`audit_log` (table in `db/models.py`, indexed on `ts`) records:

- kill switch engage/disengage and mode changes (`risk/kill_switch.py`,
  `execution/modes.py`, `api/controls.py`);
- every order intent decision (`order_intent_approved` /
  `order_intent_rejected` with the risk/filter payload,
  `signals/order_intent.py`);
- every OMS transition (`order_submitted`, `order_filled`,
  `position_opened`, `position_exit_fill`, `order_rejected`,
  `order_cancelled`, `broker_error`, `reconciliation_mismatch`,
  `reconciliation_halt_cleared`, manual overrides);
- pipeline idempotency markers (`bar_processed`, category `pipeline`) and
  failure halts (`data_quality_halt`, `db_error_halt`);
- review-queue transitions and evaluation writes (Phase 6).

Access: `GET /api/audit` (token-protected) with `limit`, `category`, `action`
filters; the dashboard shows an audit tail on `/status`.

Honest limits: the log is an ordinary database table. It is **append-only by
application convention**, not tamper-evident: a DB administrator (or anyone
with SQL access) can edit or delete rows, and there is no hash chain,
signature, external shipping or WORM storage. Retention/purge is not
implemented; the table grows without bound. Nothing redacts data after the
fact.

## 8. What is NOT protected

- **Transport is plaintext HTTP in the compose stack.** TLS termination is
  expected at a reverse proxy (see `docs/DEPLOYMENT.md`); without it, the API
  token, WebSocket events and dashboard traffic travel in clear text. The
  WebSocket token is in the query string and can appear in proxy access logs
  unless redacted.
- **Single shared API token**, no users, roles, MFA, expiry, rotation or
  revocation list. Anyone with the token can do everything the API allows,
  including releasing the kill switch and enabling autonomous mode.
- **No rate limiting / brute-force lockout** on the API or login endpoint;
  the token is compared in constant time but a strong random token is the only
  defense.
- **FastAPI docs endpoints (`/docs`, `/redoc`, `/openapi.json`) are public**
  and expose the API schema. Disable them or restrict at the proxy for a
  public deployment.
- **Database at rest is not encrypted** by this codebase (rely on disk/volume
  encryption) and the compose file uses a trivial default Postgres password
  (`olamyad`) on a published port `5432:5432`; Redis has no password and is
  published on `6379:6379`. Do not expose these ports publicly; change the
  password and bind to localhost in production.
- **Host compromise**: an attacker with root/shell on the host can read env
  vars, the session key, the live browser profile, the DB and the API token.
  Nothing here defends against that. No container hardening/seccomp/AppArmor
  profiles are included beyond a non-root user.
- **Platform terms and account risk**: browser automation may violate the
  platform's terms or trigger account freezes. The B0 audit (see
  `ARCHITECTURE.md`) records the Olymptrade terms; this code does not protect
  against the platform disabling an account, and withdrawals/deposits are out
  of scope (no such code exists).
- **No signed binaries / supply-chain attestation**: pip/npm packages and the
  Playwright browser download are trusted as installed.
- **Logs are not centrally collected**; a compromised host can delete them
  and the audit table.
- **Playwright driver is untested in this sandbox** (no browser, no network);
  a real-browser run is a required gate (see `docs/BROWSER_WORKER.md`).
- **No live exchange key verification** exists yet (Phase 5 exchange path not
  wired). The no-withdrawal policy is a design rule, not an enforced runtime
  check in this build.

## 9. Operational security checklist before any live use

- [ ] Set a long random `API_TOKEN` (32+ bytes), never reuse the sample
      `change-me`; keep it out of shell history and logs.
- [ ] Terminate TLS at a reverse proxy; do not expose `8000`, `5432`, `6379`
      publicly.
- [ ] Disable or gate `/docs` and `/openapi.json` at the proxy.
- [ ] Set a strong Postgres password and Redis password (or keep Redis on a
      private network); update `DATABASE_URL`.
- [ ] Install `cryptography` in the browser worker image and verify the
      session file records `x25519-hkdf-sha256-chacha20poly1305`.
- [ ] Put `OLAMYAD_SESSION_KEY_FILE` on a 0600 file outside the repo (or a
      secret mount), and back it up separately from the session file.
- [ ] Confirm the platform account is the demo account and that the
      prohibited-strategy filters stay on.
- [ ] Drill the incident runbook (`docs/RUNBOOK.md`) and the backup/restore
      procedure on the real host before live funds are involved.
