# Olamyad Agent Dashboard (Next.js 15 + Tailwind)

Mobile-first operator dashboard for the trading agent API (`src/olamyad_agent/api`).
Code only in this repo: nothing here is installed or built by the Python test suite.

## Pages

- `/login` — paste the API token (stored in `localStorage`, sent as `X-API-Token`)
- `/` — overview: equity curve, PnL today, open positions, latest signals
- `/signals` — signals feed with rationale and Approve / Reject on pending manual-approval orders
- `/positions` — open and closed positions, orders history with fills
- `/strategies` — per-strategy performance from recorded trades
- `/status` — system status, live WebSocket events, audit tail and controls:
  START, ENABLE SIGNALS, PAUSE, STOP, MANUAL APPROVAL, ENABLE AUTONOMOUS (two-tap confirm, sends `explicit: true`), EMERGENCY STOP (kill switch)

## Run locally

1. Start the API from the repo root:

   ```bash
   export API_TOKEN=change-me
   uvicorn olamyad_agent.api.app:app --host 0.0.0.0 --port 8000
   ```

   (or `docker compose up api worker` with `API_TOKEN` set in the environment/compose file)

2. Install and run the dashboard:

   ```bash
   cd dashboard
   npm install
   cp .env.local.example .env.local   # optional, defaults to http://localhost:8000
   npm run dev
   ```

   Open http://localhost:3000 and sign in with the same `API_TOKEN`.

3. Production build:

   ```bash
   npm run build
   npm start
   ```

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `NEXT_PUBLIC_API_URL` | `http://localhost:8000` | Base URL of the trading agent API (WebSocket URL is derived from it) |

The API allows CORS from `http://localhost:3000` and `http://127.0.0.1:3000`.
If you serve the dashboard from another origin, add it to the CORS list in
`src/olamyad_agent/api/app.py`.

## API endpoints used

- `GET /api/status`
- `GET /api/signals?include_rationale=true`, `GET /api/signals/{id}`
- `GET /api/positions`, `GET /api/orders`, `GET /api/orders/history`
- `GET /api/equity-curve`, `GET /api/strategies/performance`, `GET /api/audit`
- `POST /api/control/mode` `{mode, explicit, reason}`
- `POST /api/control/state` `{action: start|pause|stop|enable_signals}`
- `POST /api/control/kill-switch` `{engaged, reason}`
- `POST /api/control/orders/{id}/approve`, `POST /api/control/orders/{id}/reject`
- `WS /ws?token=...` — events `{type: new_signal|fill|close|alert, data, ts}`

All `/api/*` routes and `/ws` require the token; `/health` is public.
