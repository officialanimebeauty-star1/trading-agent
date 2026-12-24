"use client";

import { useCallback, useEffect, useState } from "react";
import { api, ApiError, type OrderWithFills, type Position } from "@/lib/api";
import { fmtNum, fmtPrice, fmtTime, pnlClass, statusBadgeClass } from "@/lib/format";

export default function PositionsPage() {
  const [positions, setPositions] = useState<Position[]>([]);
  const [orders, setOrders] = useState<OrderWithFills[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  const load = useCallback(async () => {
    setError(null);
    try {
      const [pos, hist] = await Promise.all([
        api.positions({ limit: 200 }),
        api.orderHistory(100),
      ]);
      setPositions(pos.positions);
      setOrders(hist.orders);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : err instanceof Error ? err.message : "Load failed");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    load();
    const timer = setInterval(load, 20_000);
    return () => clearInterval(timer);
  }, [load]);

  const open = positions.filter((p) => p.status === "open");
  const closed = positions.filter((p) => p.status !== "open");

  return (
    <div className="space-y-4">
      <h1 className="text-lg font-semibold">Positions &amp; history</h1>

      {error && (
        <p className="rounded-xl border border-rose-500/40 bg-rose-500/10 px-3 py-2 text-sm text-rose-300">
          {error}
        </p>
      )}

      {loading ? (
        <p className="text-sm text-slate-400">Loading…</p>
      ) : (
        <>
          <section className="card">
            <h2 className="mb-2 text-sm font-semibold text-slate-200">Open ({open.length})</h2>
            {open.length === 0 ? (
              <p className="text-sm text-slate-400">No open positions.</p>
            ) : (
              <ul className="divide-y divide-slate-800">
                {open.map((pos) => (
                  <li key={pos.id} className="flex items-start justify-between gap-2 py-2 text-sm">
                    <div>
                      <p className="font-medium">
                        {pos.symbol}{" "}
                        <span className={pos.direction === "long" ? "text-emerald-300" : "text-rose-300"}>
                          {pos.direction}
                        </span>
                      </p>
                      <p className="text-xs text-slate-400">
                        entry {fmtPrice(pos.entry_price)} · qty {fmtNum(pos.quantity, 6)} · SL{" "}
                        {fmtPrice(pos.stop_loss)} · TP1 {fmtPrice(pos.tp1)}
                      </p>
                    </div>
                    <span className="text-xs text-slate-500">{fmtTime(pos.opened_at)}</span>
                  </li>
                ))}
              </ul>
            )}
          </section>

          <section className="card">
            <h2 className="mb-2 text-sm font-semibold text-slate-200">Closed ({closed.length})</h2>
            {closed.length === 0 ? (
              <p className="text-sm text-slate-400">No closed positions yet.</p>
            ) : (
              <ul className="divide-y divide-slate-800">
                {closed.map((pos) => (
                  <li key={pos.id} className="flex items-start justify-between gap-2 py-2 text-sm">
                    <div>
                      <p className="font-medium">
                        {pos.symbol}{" "}
                        <span className={pos.direction === "long" ? "text-emerald-300" : "text-rose-300"}>
                          {pos.direction}
                        </span>
                      </p>
                      <p className="text-xs text-slate-400">
                        {fmtPrice(pos.entry_price)} → {fmtPrice(pos.exit_price)} · qty{" "}
                        {fmtNum(pos.quantity, 6)} · closed {fmtTime(pos.closed_at)}
                      </p>
                    </div>
                    <span className={`text-sm font-semibold ${pnlClass(pos.realized_pnl)}`}>
                      {fmtNum(pos.realized_pnl, 2)}
                    </span>
                  </li>
                ))}
              </ul>
            )}
          </section>

          <section className="card">
            <h2 className="mb-2 text-sm font-semibold text-slate-200">Orders history ({orders.length})</h2>
            {orders.length === 0 ? (
              <p className="text-sm text-slate-400">No orders yet.</p>
            ) : (
              <ul className="divide-y divide-slate-800">
                {orders.map((order) => (
                  <li key={order.id} className="py-2 text-sm">
                    <div className="flex items-start justify-between gap-2">
                      <div>
                        <p className="font-medium">
                          #{order.id} {order.symbol}{" "}
                          <span className={order.side === "buy" ? "text-emerald-300" : "text-rose-300"}>
                            {order.side}
                          </span>{" "}
                          <span className="text-xs font-normal text-slate-400">
                            {fmtNum(order.quantity, 6)} · {order.order_type}
                          </span>
                        </p>
                        <p className="text-xs text-slate-500">
                          {order.mode} · {order.venue} · {fmtTime(order.created_at)}
                        </p>
                      </div>
                      <span className={`badge shrink-0 ${statusBadgeClass(order.status)}`}>
                        {order.status}
                      </span>
                    </div>
                    {order.fills.length > 0 && (
                      <ul className="mt-1 space-y-0.5 pl-3 text-[11px] text-slate-400">
                        {order.fills.map((fill) => (
                          <li key={fill.id}>
                            fill {fill.venue_fill_id}: {fmtNum(fill.quantity, 6)} @ {fmtPrice(fill.price)} (fee{" "}
                            {fmtNum(fill.fee, 4)}) · {fmtTime(fill.filled_at)}
                          </li>
                        ))}
                      </ul>
                    )}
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
