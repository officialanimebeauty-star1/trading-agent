"use client";

import { useCallback, useEffect, useState } from "react";
import { api, ApiError, type StrategyPerformance } from "@/lib/api";
import { fmtNum, fmtPct, pnlClass } from "@/lib/format";

export default function StrategiesPage() {
  const [items, setItems] = useState<StrategyPerformance[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  const load = useCallback(async () => {
    setError(null);
    try {
      const res = await api.strategyPerformance();
      setItems(res.strategies);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : err instanceof Error ? err.message : "Load failed");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    load();
    const timer = setInterval(load, 30_000);
    return () => clearInterval(timer);
  }, [load]);

  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between">
        <h1 className="text-lg font-semibold">Strategy performance</h1>
        <span className="text-xs text-slate-500">computed from recorded trades</span>
      </div>

      {error && (
        <p className="rounded-xl border border-rose-500/40 bg-rose-500/10 px-3 py-2 text-sm text-rose-300">
          {error}
        </p>
      )}

      {loading ? (
        <p className="text-sm text-slate-400">Loading…</p>
      ) : items.length === 0 ? (
        <p className="card text-sm text-slate-400">No strategies have produced records yet.</p>
      ) : (
        <ul className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          {items.map((s) => (
            <li key={s.strategy_id} className="card space-y-3">
              <div className="flex items-start justify-between gap-2">
                <div>
                  <p className="text-sm font-semibold">{s.name}</p>
                  <p className="text-xs text-slate-400">
                    v{s.version} · {s.timeframe} · {(s.symbols || []).join(", ") || "no symbols"}
                  </p>
                </div>
                <span
                  className={`badge ${
                    s.is_active
                      ? "border-emerald-500/30 bg-emerald-500/10 text-emerald-300"
                      : "border-slate-700 bg-slate-800 text-slate-400"
                  }`}
                >
                  {s.is_active ? "active" : "inactive"}
                </span>
              </div>

              <div className="grid grid-cols-3 gap-2 text-center">
                <div className="rounded-xl bg-slate-950/60 p-2">
                  <p className="text-[10px] uppercase text-slate-500">Trades</p>
                  <p className="text-sm font-semibold">{s.trades_closed}</p>
                </div>
                <div className="rounded-xl bg-slate-950/60 p-2">
                  <p className="text-[10px] uppercase text-slate-500">Win rate</p>
                  <p className="text-sm font-semibold">{fmtPct(s.win_rate)}</p>
                </div>
                <div className="rounded-xl bg-slate-950/60 p-2">
                  <p className="text-[10px] uppercase text-slate-500">Profit factor</p>
                  <p className="text-sm font-semibold">{fmtNum(s.profit_factor, 2)}</p>
                </div>
              </div>

              <div className="flex items-center justify-between text-xs text-slate-400">
                <span>
                  PnL{" "}
                  <span className={`font-semibold ${pnlClass(s.total_realized_pnl)}`}>
                    {fmtNum(s.total_realized_pnl, 2)}
                  </span>
                </span>
                <span>
                  avg {fmtNum(s.average_pnl, 2)} · {s.wins}W/{s.losses}L
                </span>
              </div>
              <p className="text-[11px] text-slate-500">
                signals {s.signals_total} (open {s.signals_open}, triggered {s.signals_triggered},
                executed {s.signals_executed}) · open positions {s.positions_open}
              </p>
            </li>
          ))}
        </ul>
      )}

      <p className="text-[11px] text-slate-500">
        Paper trading only. Win rate is only meaningful with a large sample; small samples are noise.
      </p>
    </div>
  );
}
