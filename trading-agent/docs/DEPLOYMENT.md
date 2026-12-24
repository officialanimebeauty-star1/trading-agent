# Deployment guide

Status: Phase 8. Covers the Python API, worker and Next.js dashboard as built
in this repository, plus the browser worker container notes from
`docs/BROWSER_WORKER.md`. Everything here is paper/signals by default; no live
exchange keys exist yet. Commands assume a checkout of `trading-agent/` on
Linux with Docker Engine + Compose v2. The build sandbox had no Docker, so
none of the compose/restore commands below were executed there — treat the
first run as a drill.

## 1. Quick start (local process, no Docker)

Requires Python 3.11+.

```bash
cd trading-agent
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"            # add ",postgres,redis,market-data" as needed
cp .env.example .env               # edit API_TOKEN and DATABASE_URL
export API_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
uvicorn olamyad_agent.api.app:app --host 127.0.0.1 --port 8000
# in another shell:
python3 -m olamyad_agent.worker.main
python3 run_tests.py               # offline suite
python3 scripts/report.py          # suite counts + fixture backtest sample
```

Without a Postgres server the API needs a database URL it can reach; for a
throwaway local check use SQLite (tables created on startup only by tests;
for a real run prefer Postgres + Alembic):

```bash
DATABASE_URL=sqlite:///./olamyad.db alembic upgrade head 2>/dev/null || \
  python3 -c "from olamyad_agent.db.session import make_engine, create_all; create_all(make_engine('sqlite:///./olamyad.db'))"
```

## 2. Docker Compose stack

`docker-compose.yml` defines four services:

| Service | Image / build | Command | Ports | Notes |
|---|---|---|---|---|
| `db` | `postgres:16` | — | `5432:5432` | volume `pgdata`, healthcheck `pg_isready` |
| `redis` | `redis:7` | — | `6379:6379` | healthcheck `redis-cli ping`; no persistence config |
| `api` | build `.` (Dockerfile) | `uvicorn olamyad_agent.api.app:app --host 0.0.0.0 --port 8000` | `8000:8000` | healthcheck hits `/health`; runs as `appuser` |
| `worker` | build `.` | `python -m olamyad_agent.worker.main` | none | paper-broker bar-close loop |

Bring it up:

```bash
cd trading-agent
cp .env.example .env
# edit .env: set API_TOKEN (long random), and review RISK__* values
docker compose up --build -d
docker compose ps
curl -s http://localhost:8000/health
```

Run migrations (the image includes `alembic` and the `postgres` extra):

```bash
docker compose exec api alembic upgrade head
docker compose exec api alembic current
# roll back one revision (only if needed):
docker compose exec api alembic downgrade -1
```

Two migrations exist:

- `20261223_0001` initial schema (12 tables);
- `20261223_0002` `eval_reports` and `strategy_review_queue` (Phase 6).

The compose file currently passes only `DATABASE_URL`, `REDIS_URL`, `MODE` and
`API_TOKEN` (api) and `DATABASE_URL`, `REDIS_URL`, `MODE` (worker). To pass
Telegram or risk settings, either add them under the service `environment:`
block or use an `env_file: .env` entry; `RISK__*` keys are read by
`pydantic-settings` with `__` as the nested delimiter. Example worker override
without editing the file:

```bash
docker compose run --rm \
  -e TELEGRAM_BOT_TOKEN=... -e TELEGRAM_CHAT_ID=... \
  -e RISK__RISK_PER_TRADE_PCT=0.25 \
  worker python -m olamyad_agent.worker.main
```

Stop / inspect logs:

```bash
docker compose logs -f api worker
docker compose down                 # keeps pgdata volume
docker compose down -v              # DESTROYS the database volume
```

The worker currently uses `PaperBroker` and `CcxtProvider` (needs
`ccxt` installed — the Dockerfile installs only `.[postgres]`, so install the
`market-data` extra in the image or it will raise `ProviderUnavailable`).

## 3. Environment variables

| Variable | Default | Meaning |
|---|---|---|
| `APP_ENV` | `dev` | `prod`/`production` sets `is_production` |
| `MODE` | `signal` | `analysis_only` \| `signal` \| `autonomous` (default signal) |
| `EXECUTION_MODE` | `manual_approval` | `manual_approval` \| `semi_auto` \| `autonomous` (validated; DB `system_state` is authoritative once set via API) |
| `DATABASE_URL` | `postgresql+psycopg://olamyad:olamyad@localhost:5432/olamyad` | SQLAlchemy URL; compose uses host `db` |
| `REDIS_URL` | `redis://localhost:6379/0` | Reserved for Phase 2+ streams; API/worker start without it |
| `API_TOKEN` | empty (fail closed) | Static token for `/api/*` and `/ws`; **set it** |
| `LOG_LEVEL` | `INFO` | root log level |
| `LOG_JSON` | `false` | JSON lines when `true` |
| `RISK__RISK_PER_TRADE_PCT` | `0.5` | per-trade risk % |
| `RISK__MAX_DAILY_LOSS_PCT` | `3.0` | daily loss cap % |
| `RISK__MAX_DRAWDOWN_PCT` | `10.0` | max drawdown % |
| `RISK__MAX_OPEN_POSITIONS` | `3` | open positions cap |
| `RISK__MAX_POSITIONS_PER_SYMBOL` | `1` | per-symbol cap |
| `RISK__MAX_TRADES_PER_DAY` | `5` | daily trade cap |
| `RISK__MIN_RR` | `1.5` | minimum RR at TP1 |
| `RISK__MAX_CONSECUTIVE_LOSSES` | `3` | losses before cooldown |
| `RISK__COOLDOWN_MINUTES` | `60` | cooldown minutes |
| `RISK__LOT_STEP` | `0.00001` | quantity rounding step |
| `RISK__MIN_NOTIONAL` | `10.0` | minimum order notional |
| `TELEGRAM_BOT_TOKEN` | unset | enables Telegram notifications with chat id |
| `TELEGRAM_CHAT_ID` | unset | target chat |
| `OLAMYAD_SESSION_KEY_FILE` | unset | path to 0600 session key file **outside the repo** (browser worker) |
| `OLAMYAD_SESSION_KEY` | unset | base64url/hex 32-byte session key alternative |
| `NEXT_PUBLIC_API_URL` | `http://localhost:8000` | dashboard build/run-time API base (WebSocket derived) |

Never commit `.env`. The `.env.example` values are non-secret placeholders
except `API_TOKEN=change-me`, which must be replaced.

## 4. Running the dashboard

The Next.js 15 + Tailwind dashboard lives in `dashboard/` and is **not built
or installed by the Python test suite** (npm not available in the build
sandbox).

```bash
cd dashboard
npm install
cp .env.local.example .env.local   # optional; defaults to http://localhost:8000
npm run dev                        # http://localhost:3000
# production:
npm run build && npm start
```

Sign in at `/login` with the same `API_TOKEN`. It is kept in browser
`localStorage` and sent as `X-API-Token`. If you serve the dashboard from an
origin other than `http://localhost:3000` / `http://127.0.0.1:3000`, add it to
the CORS list in `src/olamyad_agent/api/app.py`.

Pages: `/` overview and equity curve, `/signals` with approve/reject,
`/positions`, `/strategies`, `/status` (live events, audit tail, START /
PAUSE / STOP / ENABLE SIGNALS / MANUAL APPROVAL / ENABLE AUTONOMOUS /
EMERGENCY STOP).

## 5. TLS reverse proxy notes

The API speaks plain HTTP and the dashboard is a static/Node app. In any
non-local deployment terminate TLS at a reverse proxy and do not publish
`8000`, `5432` or `6379` on a public interface.

Example nginx (WebSocket upgrade + token-bearing query strings stay out of
access logs):

```nginx
server {
    listen 443 ssl http2;
    server_name trader.example.com;
    ssl_certificate     /etc/letsencrypt/live/trader.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/trader.example.com/privkey.pem;

    location /ws {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host $host;
        proxy_read_timeout 3600s;
    }
    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto https;
        # avoid logging the ?token= query string used by the WebSocket
        log_format noredact escape=json '$remote_addr "$request_method $uri" $status';
        access_log /var/log/nginx/api_access.log noredact;
    }
    # optionally block the FastAPI docs on a public host:
    location ~ ^/(docs|redoc|openapi.json)$ { return 404; }
}
```

Caddy equivalent:

```bash
caddy reverse-proxy --from https://trader.example.com --to http://127.0.0.1:8000
```

Notes:

- The dashboard sends the token as `X-API-Token`; the browser WebSocket API
  cannot set headers, so the dashboard uses `?token=...`. Query strings can
  land in proxy/access logs — keep the proxy log format above or restrict
  access.
- Bind compose ports to localhost (`127.0.0.1:8000:8000`) or remove the API
  `ports:` mapping and let the proxy reach it over a docker network.
- Set `X-Forwarded-Proto`/`Host` consistently; the API does not currently use
  them for URL generation.
- Change the default Postgres password and do not expose `5432`/`6379`.

## 6. Backup and restore

### What to back up

1. **PostgreSQL** (`pgdata` volume): all trading/audit/evaluation state.
2. **Browser session file and its key** (when the browser worker is used):
   the encrypted session file (outside the repo) and
   `OLAMYAD_SESSION_KEY_FILE` / `OLAMYAD_SESSION_KEY`. Keep them
   **separately** — a stolen pair is a platform session; a lost key means the
   session file is useless and re-login is required.
3. **Configuration secrets**: `.env` / API token / Telegram token, stored in a
   password manager or secret store, not next to the DB dump.
4. The repository checkout/version (git tag or commit id).

### Backup commands (Compose stack)

```bash
cd trading-agent
mkdir -p backups && chmod 700 backups
STAMP=$(date +%Y%m%d-%H%M%S)
docker compose exec -T db pg_dump -U olamyad -d olamyad -Fc \
  > "backups/olamyad-${STAMP}.dump"
chmod 600 "backups/olamyad-${STAMP}.dump"
# Optional logical SQL copy for inspection:
docker compose exec -T db pg_dump -U olamyad -d olamyad --schema-only > "backups/schema-${STAMP}.sql"
```

The dump contains trading records and the audit log (no passwords, no session
cookies). Encrypt it at rest (`age`/`gpg`) and copy it off the host. A backup
cron entry must also rotate old dumps; nothing prunes them automatically.

### Restore procedure

Practice this on a scratch volume before live funds are involved. The steps
below restore over a stopped stack:

```bash
cd trading-agent
STAMP=YYYYMMDD-HHMMSS
docker compose stop api worker
# restore into the existing database (drop/recreate objects from the dump):
docker compose exec -T db pg_restore --clean --if-exists --no-owner \
  -U olamyad -d olamyad < "backups/olamyad-${STAMP}.dump"
# verify schema revision and row counts:
docker compose exec api alembic current
docker compose exec api alembic upgrade head
docker compose exec -T db psql -U olamyad -d olamyad -c \
  "select 'signals' t, count(*) from signals union all select 'orders', count(*) from orders union all select 'positions', count(*) from positions union all select 'audit_log', count(*) from audit_log;"
docker compose start api worker
curl -s http://localhost:8000/health
# with the token:
curl -s -H "X-API-Token: $API_TOKEN" http://localhost:8000/api/status
```

Clean-volume variant (new host or lost volume):

```bash
docker compose stop api worker
docker compose down                      # keeps/removes containers; volume stays unless -v
docker volume rm trading-agent_pgdata    # only when you intend a fresh volume
docker compose up -d db
docker compose exec -T db psql -U olamyad -d postgres -c \
  "CREATE DATABASE olamyad OWNER olamyad;"
docker compose exec -T db pg_restore --no-owner -U olamyad -d olamyad \
  < "backups/olamyad-${STAMP}.dump"
docker compose up -d api worker
docker compose exec api alembic upgrade head
```

After restore: verify the kill switch state (`/api/status`), the execution
mode (`system_state.execution_mode`), and that the restored audit tail looks
right. Restore the browser session file + key only if you trust the backup
location; otherwise delete the encrypted session file and log in manually
again.

## 7. Logging and rotation

- The application logs to **stderr**, one line per event, either plain text
  or JSON (`LOG_JSON=true`). The JSON formatter keeps a fixed allowlist of
  extra fields and never logs request headers, tokens or session data.
- `uvicorn` writes access/error logs to stderr as well.
- Compose's default `json-file` driver grows without bound. Set rotation per
  service:

```yaml
services:
  api:
    logging:
      driver: json-file
      options:
        max-size: "10m"
        max-file: "5"
  worker:
    logging:
      driver: json-file
      options:
        max-size: "10m"
        max-file: "5"
```

- The `audit_log` table is not rotated or pruned by the application; archive
  or purge rows on a schedule you define (`pg_dump` + `DELETE` policy) after
  deciding the retention period.
- Avoid `LOG_LEVEL=DEBUG` in production; error tracebacks may include local
  paths.

## 8. Browser worker deployment notes

The browser worker is a separate process/container (see
`docs/BROWSER_WORKER.md` for the full contract):

- one worker per platform account, Playwright Chromium headless, non-root,
  persistent profile mounted on an ephemeral tmpfs volume;
- no database credentials and no exchange keys; only its own session key
  (`OLAMYAD_SESSION_KEY_FILE` mounted 0600 outside the repo, or
  `OLAMYAD_SESSION_KEY`);
- all communication with the rest of the system goes through the API;
- install `cryptography` in that image to use the X25519 + ChaCha20-Poly1305
  session envelope;
- the Playwright adapter (`browser/driver.py:PlaywrightDriver`) has not been
  run against a real browser in this build — the first container run must
  exercise launch, login page, XHR/WS capture, storage-state save/restore and
  clean close (checklist in `docs/BROWSER_WORKER.md`).

## 9. Upgrade / rollback checklist

1. Back up the DB (section 6) and note the current git commit.
2. Pull/build the new image, run `alembic upgrade head` on the new schema.
3. Smoke test `/health`, `/api/status`, one bar cycle in logs.
4. Roll back: stop services, restore the DB dump, check out the previous
   commit, rebuild, `alembic downgrade` only if the dump predates the new
   migration (restoring the dump is the safer route).
