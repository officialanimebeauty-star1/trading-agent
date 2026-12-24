// Typed API client for the Olamyad trading agent API (Phase 5b).
// The API token is stored in localStorage after login and sent as X-API-Token.

export type ExecutionMode = "manual_approval" | "semi_auto" | "autonomous";
export type RunState = "running" | "paused" | "stopped" | string;

export interface KillSwitchState {
  engaged: boolean;
  reason: string | null;
  engaged_at: string | null;
}

export interface SystemStatus {
  status: string;
  version: string;
  env: string | null;
  mode: string;
  active_mode: string;
  run_state: RunState;
  execution_mode: ExecutionMode;
  kill_switch: KillSwitchState;
  server_time: string;
  ws_subscribers?: number;
}

export interface Signal {
  id: number;
  strategy_id: number | null;
  strategy_version: number | null;
  symbol: string;
  timeframe: string;
  direction: "long" | "short";
  status: string;
  entry_zone_low: number | null;
  entry_zone_high: number | null;
  entry_price: number | null;
  stop_loss: number | null;
  tp1: number | null;
  tp2: number | null;
  tp3: number | null;
  rr: number | null;
  confidence: number | null;
  confidence_sample_size: number | null;
  invalidation: number | null;
  expires_at: string | null;
  created_at: string | null;
  updated_at: string | null;
  rationale?: Record<string, unknown>;
}

export interface SignalDetail extends Signal {
  rationale: Record<string, unknown>;
  orders: Order[];
}

export interface Order {
  id: number;
  signal_id: number | null;
  idempotency_key: string;
  venue: string;
  symbol: string;
  side: "buy" | "sell";
  order_type: string;
  mode: string;
  quantity: number | null;
  limit_price: number | null;
  stop_loss: number | null;
  take_profit: number | null;
  status: string;
  broker_order_id: string | null;
  submitted_at: string | null;
  filled_at: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface OrderWithFills extends Order {
  fills: Fill[];
}

export interface Fill {
  id: number;
  order_id: number | null;
  venue_fill_id: string | null;
  quantity: number | null;
  price: number | null;
  fee: number | null;
  fee_currency: string | null;
  filled_at: string | null;
}

export interface Position {
  id: number;
  venue: string;
  symbol: string;
  direction: "long" | "short";
  quantity: number | null;
  entry_price: number | null;
  stop_loss: number | null;
  tp1: number | null;
  tp2: number | null;
  tp3: number | null;
  status: string;
  signal_id: number | null;
  opened_at: string | null;
  closed_at: string | null;
  exit_price: number | null;
  realized_pnl: number | null;
}

export interface EquityPoint {
  id: number;
  ts: string | null;
  equity: number | null;
  balance: number | null;
  unrealized_pnl: number | null;
  realized_pnl_day: number | null;
  source: string;
}

export interface StrategyPerformance {
  strategy_id: number;
  name: string;
  version: number;
  timeframe: string;
  symbols: string[];
  is_active: boolean;
  signals_total: number;
  signals_open: number;
  signals_triggered: number;
  signals_executed: number;
  positions_open: number;
  trades_closed: number;
  wins: number;
  losses: number;
  win_rate: number | null;
  total_realized_pnl: number;
  average_pnl: number | null;
  profit_factor: number | null;
  gross_profit: number;
  gross_loss: number;
}

export interface AuditEntry {
  id: number;
  ts: string | null;
  category: string;
  actor: string;
  action: string;
  entity_type: string | null;
  entity_id: string | null;
  payload: Record<string, unknown>;
  reason: string | null;
}

export interface ApprovalResult {
  order_id: number;
  order_status: string;
  approved?: boolean;
  rejected?: boolean;
  changed: boolean;
  execution: {
    status: string;
    order_id: number | null;
    broker_order_id: string | null;
    position_id: number | null;
    fill_ids: string[];
    reason: string | null;
    order_status: string | null;
  } | null;
}

export interface BusEvent {
  type: string;
  data: Record<string, unknown>;
  ts: string | null;
}

const TOKEN_KEY = "olamyad_api_token";

export function apiBaseUrl(): string {
  return (process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000").replace(/\/$/, "");
}

export function getToken(): string | null {
  if (typeof window === "undefined") return null;
  try {
    return window.localStorage.getItem(TOKEN_KEY);
  } catch {
    return null;
  }
}

export function setToken(token: string): void {
  if (typeof window === "undefined") return;
  window.localStorage.setItem(TOKEN_KEY, token.trim());
}

export function clearToken(): void {
  if (typeof window === "undefined") return;
  window.localStorage.removeItem(TOKEN_KEY);
}

export class ApiError extends Error {
  status: number;
  constructor(message: string, status: number) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

async function apiFetch<T>(path: string, options: RequestInit = {}): Promise<T> {
  const token = getToken();
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    ...(options.headers ? (options.headers as Record<string, string>) : {}),
  };
  if (token) headers["X-API-Token"] = token;
  let response: Response;
  try {
    response = await fetch(`${apiBaseUrl()}${path}`, {
      ...options,
      headers,
      cache: "no-store",
    });
  } catch {
    throw new ApiError("Cannot reach the API. Is it running and is NEXT_PUBLIC_API_URL correct?", 0);
  }
  if (!response.ok) {
    let detail = response.statusText || `HTTP ${response.status}`;
    try {
      const body = await response.json();
      if (body && typeof body.detail === "string") detail = body.detail;
    } catch {
      // keep status text
    }
    throw new ApiError(detail, response.status);
  }
  return (await response.json()) as T;
}

function post<T>(path: string, body?: unknown): Promise<T> {
  return apiFetch<T>(path, { method: "POST", body: body === undefined ? undefined : JSON.stringify(body) });
}

export const api = {
  status: () => apiFetch<SystemStatus>("/api/status"),
  signals: (params: { status?: string; symbol?: string; limit?: number } = {}) => {
    const query = new URLSearchParams({ include_rationale: "true" });
    query.set("limit", String(params.limit ?? 50));
    if (params.status) query.set("status", params.status);
    if (params.symbol) query.set("symbol", params.symbol);
    return apiFetch<{ signals: Signal[]; count: number }>(`/api/signals?${query.toString()}`);
  },
  signal: (id: number) => apiFetch<SignalDetail>(`/api/signals/${id}`),
  positions: (params: { status?: string; limit?: number } = {}) => {
    const query = new URLSearchParams();
    if (params.status) query.set("status", params.status);
    query.set("limit", String(params.limit ?? 200));
    return apiFetch<{ positions: Position[]; count: number }>(`/api/positions?${query.toString()}`);
  },
  orders: (params: { status?: string; limit?: number } = {}) => {
    const query = new URLSearchParams();
    if (params.status) query.set("status", params.status);
    query.set("limit", String(params.limit ?? 200));
    return apiFetch<{ orders: Order[]; count: number }>(`/api/orders?${query.toString()}`);
  },
  orderHistory: (limit = 100) =>
    apiFetch<{ orders: OrderWithFills[]; count: number }>(`/api/orders/history?limit=${limit}`),
  equityCurve: (limit = 200) =>
    apiFetch<{ points: EquityPoint[]; count: number }>(`/api/equity-curve?limit=${limit}`),
  strategyPerformance: () =>
    apiFetch<{ strategies: StrategyPerformance[]; count: number }>("/api/strategies/performance"),
  audit: (limit = 50) =>
    apiFetch<{ entries: AuditEntry[]; count: number }>(`/api/audit?limit=${limit}`),
  setMode: (mode: ExecutionMode, explicit = false, reason = "") =>
    post<{ execution_mode: ExecutionMode; mode: ExecutionMode; status: SystemStatus }>(
      "/api/control/mode",
      { mode, explicit, reason },
    ),
  setKillSwitch: (engaged: boolean, reason = "") =>
    post<{ engaged: boolean; reason: string | null; changed: boolean; status: SystemStatus }>(
      "/api/control/kill-switch",
      { engaged, reason },
    ),
  setRunState: (action: "start" | "pause" | "stop" | "enable_signals") =>
    post<{ action: string; active_mode: string; run_state: RunState; changed: boolean; status: SystemStatus }>(
      "/api/control/state",
      { action },
    ),
  approveOrder: (orderId: number) =>
    post<ApprovalResult>(`/api/control/orders/${orderId}/approve`),
  rejectOrder: (orderId: number, reason = "rejected_by_user") =>
    post<ApprovalResult>(`/api/control/orders/${orderId}/reject`, { reason }),
  wsUrl: (token: string | null): string => {
    const base = apiBaseUrl().replace(/^http/, "ws");
    return `${base}/ws${token ? `?token=${encodeURIComponent(token)}` : ""}`;
  },
};
