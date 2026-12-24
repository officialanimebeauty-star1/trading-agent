"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import EquityCurve from "@/components/EquityCurve";
import {
  api,
  ApiError,
  type EquityPoint,
  type Position,
  type Signal,
  type SystemStatus,
} from "@/lib/api";
import { fmtNum, fmtPrice, fmtTime, pnlClass, statusBadgeClass } from "@/lib/format";

export default function OverviewPage() {
  const [status, setStatus] = useState<SystemStatus | null>(null);
  const [equity, setEquity] = useState<EquityPoint[]>([]);
  const [positions, setPositions] = useState<Position[]>([]);
  const [signals, setSignals] = useState<Signal[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  const load = useCallback(async () => {
    setError(null);
    try {
      const [s, eq, pos, sig] = await Promise.all([
        api.status(),
        api.equityCurve(200),
        api.positions({ status: "open" }),
        api.signals({ limit: 5 }),
      ]);
      setStatus(s);
      setEquity(eq.points);
      setPositions(pos.positions);
      setSignals(sig.signals);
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

  const lastPoint = equity.length ? equity[equity.length - 1] : null;
  const realizedToday = lastPoint?.realized_pnl_day ?? 0;
  const unrealized = lastPoint?.unrealized_pnl ?? 0;
  const totalPnlToday = realizedToday + unrealized;

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h1 className="text-lg font-semibold">Overview</h1>
        {status && (
          <div className="flex flex-wrap gap-1.5 text-[11px]">
            <span className={`badge ${status.kill_switch.engaged ? "border-rose-500/40 bg-rose-500/15 text-rose-300" : "border-emerald-500/30 bg-emerald-500/10 text-emerald-300"}`}>
              {status.kill_switch.engaged ? "KILL SWITCH ON" : "KILL SWITCH OFF"}
            </span>
            <span className="badge border-slate-700 bg-slate-800 text-slate-300">
              {status.run_state}
            </span>
            <span className="badge border-indigo-500/30 bg-indigo-500/10 text-indigo-300">
              {status.execution_mode}
            </span>
          </div>
        )}
      </div>

      {error && (
        <p className="rounded-xl border border-rose-500/40 bg-rose-500/10 px-3 py-2 text-sm text-rose-300">
          {error}
        </p>
      )}

      {loading && !status ? (
        <p className="text-sm text-slate-400">Loading…</p>
      ) : (
        <>
          <section className="grid grid-cols-1 gap-3 sm:grid-cols-3">
            <div className="card">
              <p className="text-xs uppercase tracking-wide text-slate-400">Equity</p>
              <p className="mt-1 text-2xl font-semibold">{fmtNum(lastPoint?.equity, 2)}</p>
              <p className="mt-1 text-xs text-slate-400">
                balance {fmtNum(lastPoint?.balance, 2)}
              </p>
            </div>
            <div className="card">
              <p className="text-xs uppercase tracking-wide text-slate-400">PnL today</p>
              <p className={`mt-1 text-2xl font-semibold ${pnlClass(totalPnlToday)}`}>
                {fmtNum(totalPnlToday, 2)}
              </p>
              <p className="mt-1 text-xs text-slate-400">
                realized {fmtNum(realizedToday, 2)} · unrealized {fmtNum(unrealized, 2)}
              </p>
            </div>
            <div className="card">
              <p className="text-xs uppercase tracking-wide text-slate-400">Open positions</p>
              <p className="mt-1 text-2xl font-semibold">{positions.length}</p>
              <p className="mt-1 text-xs text-slate-400">
                {status?.ws_subscribers !== undefined ? `${status.ws_subscribers} live clients` : "paper account"}
              </p>
            </div>
          </section>

          <section className="card">
            <div className="mb-2 flex items-center justify-between">
              <h2 className="text-sm font-semibold text-slate-200">Equity curve</h2>
              <span className="text-xs text-slate-500">{equity.length} points</span>
            </div>
            <EquityCurve points={equity} />
          </section>

          <section className="card">
            <div className="mb-2 flex items-center justify-between">
              <h2 className="text-sm font-semibold text-slate-200">Open positions</h2>
              <Link href="/positions" className="text-xs text-indigo-300">
                View all
              </Link>
            </div>
            {positions.length === 0 ? (
              <p className="text-sm text-slate-400">No open positions.</p>
            ) : (
              <ul className="divide-y divide-slate-800">
                {positions.map((pos) => (
                  <li key={pos.id} className="flex items-center justify-between gap-2 py-2 text-sm">
                    <div>
                      <p className="font-medium">
                        {pos.symbol}{" "}
                        <span className={pos.direction === "long" ? "text-emerald-300" : "text-rose-300"}>
                          {pos.direction}
                        </span>
                      </p>
                      <p className="text-xs text-slate-400">
                        entry {fmtPrice(pos.entry_price)} · SL {fmtPrice(pos.stop_loss)} · qty {fmtNum(pos.quantity, 6)}
                      </p>
                    </div>
                    <span className="text-xs text-slate-500">{fmtTime(pos.opened_at)}</span>
                  </li>
                ))}
              </ul>
            )}
          </section>

          <section className="card">
            <div className="mb-2 flex items-center justify-between">
              <h2 className="text-sm font-semibold text-slate-200">Latest signals</h2>
              <Link href="/signals" className="text-xs text-indigo-300">
                Signals feed
              </Link>
            </div>
            {signals.length === 0 ? (
              <p className="text-sm text-slate-400">No signals yet.</p>
            ) : (
              <ul className="divide-y divide-slate-800">
                {signals.map((sig) => (
                  <li key={sig.id} className="flex items-center justify-between gap-2 py-2 text-sm">
                    <div>
                      <p className="font-medium">
                        {sig.symbol}{" "}
                        <span className={sig.direction === "long" ? "text-emerald-300" : "text-rose-300"}>
                          {sig.direction}
                        </span>{" "}
                        <span className="text-xs text-slate-400">{sig.timeframe}</span>
                      </p>
                      <p className="text-xs text-slate-400">
                        zone {fmtPrice(sig.entry_zone_low)}–{fmtPrice(sig.entry_zone_high)} · SL{" "}
                        {fmtPrice(sig.stop_loss)} · RR {fmtNum(sig.rr, 2)}
                      </p>
                    </div>
                    <div className="text-right">
                      <span className={`badge ${statusBadgeClass(sig.status)}`}>{sig.status}</span>
                      <p className="mt-1 text-[10px] text-slate-500">{fmtTime(sig.created_at)}</p>
                    </div>
                  </li>
                ))}
              </ul>
            )}
          </section>
        </>
      )}
    </div>
  );
}
