"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import { api, ApiError, type Order, type Signal } from "@/lib/api";
import { fmtNum, fmtPrice, fmtTime, statusBadgeClass } from "@/lib/format";

function rationalePreview(rationale: Record<string, unknown> | undefined) {
  if (!rationale) return null;
  const conditions = rationale.conditions;
  const values = rationale.values;
  return (
    <div className="mt-2 space-y-1 rounded-lg border border-slate-800 bg-slate-950/60 p-2 text-[11px] text-slate-300">
      {typeof rationale.setup_bucket === "string" && (
        <p>
          <span className="text-slate-500">bucket:</span> {rationale.setup_bucket}
        </p>
      )}
      {typeof rationale.regime === "string" && (
        <p>
          <span className="text-slate-500">regime:</span> {rationale.regime}
        </p>
      )}
      {rationale.insufficient_data === true && (
        <p className="text-amber-300">
          confidence: insufficient data ({fmtNum(
            typeof rationale.confidence === "object" && rationale.confidence
              ? (rationale.confidence as Record<string, unknown>).sample_size as number | null
              : null,
            0,
          )}{" "}
          samples)
        </p>
      )}
      {conditions && typeof conditions === "object" && (
        <pre className="overflow-x-auto whitespace-pre-wrap break-words text-slate-400">
          {JSON.stringify(conditions, null, 1)}
        </pre>
      )}
      {values && typeof values === "object" && (
        <pre className="overflow-x-auto whitespace-pre-wrap break-words text-slate-500">
          {JSON.stringify(values, null, 1)}
        </pre>
      )}
    </div>
  );
}

export default function SignalsPage() {
  const [signals, setSignals] = useState<Signal[]>([]);
  const [pendingOrders, setPendingOrders] = useState<Order[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [busyOrder, setBusyOrder] = useState<number | null>(null);
  const [expanded, setExpanded] = useState<number | null>(null);
  const [loading, setLoading] = useState(true);

  const load = useCallback(async () => {
    setError(null);
    try {
      const [sig, ord] = await Promise.all([
        api.signals({ limit: 50 }),
        api.orders({ status: "pending", limit: 100 }),
      ]);
      setSignals(sig.signals);
      setPendingOrders(ord.orders);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : err instanceof Error ? err.message : "Load failed");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    load();
    const timer = setInterval(load, 15_000);
    return () => clearInterval(timer);
  }, [load]);

  const pendingBySignal = useMemo(() => {
    const map = new Map<number, Order>();
    for (const order of pendingOrders) {
      if (order.signal_id !== null) map.set(order.signal_id, order);
    }
    return map;
  }, [pendingOrders]);

  async function act(order: Order, action: "approve" | "reject") {
    setBusyOrder(order.id);
    setError(null);
    try {
      if (action === "approve") await api.approveOrder(order.id);
      else await api.rejectOrder(order.id);
      await load();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : err instanceof Error ? err.message : "Action failed");
    } finally {
      setBusyOrder(null);
    }
  }

  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between">
        <h1 className="text-lg font-semibold">Signals</h1>
        <span className="text-xs text-slate-500">{signals.length} recent</span>
      </div>

      {error && (
        <p className="rounded-xl border border-rose-500/40 bg-rose-500/10 px-3 py-2 text-sm text-rose-300">
          {error}
        </p>
      )}

      {loading ? (
        <p className="text-sm text-slate-400">Loading…</p>
      ) : signals.length === 0 ? (
        <p className="card text-sm text-slate-400">No signals yet.</p>
      ) : (
        <ul className="space-y-3">
          {signals.map((sig) => {
            const pending = pendingBySignal.get(sig.id);
            const open = expanded === sig.id;
            return (
              <li key={sig.id} className="card">
                <div className="flex items-start justify-between gap-2">
                  <div>
                    <p className="text-sm font-semibold">
                      {sig.symbol}{" "}
                      <span className={sig.direction === "long" ? "text-emerald-300" : "text-rose-300"}>
                        {sig.direction.toUpperCase()}
                      </span>{" "}
                      <span className="text-xs font-normal text-slate-400">{sig.timeframe}</span>
                    </p>
                    <p className="mt-1 text-xs text-slate-400">
                      entry {fmtPrice(sig.entry_zone_low)}–{fmtPrice(sig.entry_zone_high)} · SL{" "}
                      {fmtPrice(sig.stop_loss)} · TP1 {fmtPrice(sig.tp1)} · RR {fmtNum(sig.rr, 2)}
                    </p>
                    <p className="mt-0.5 text-[11px] text-slate-500">
                      #{sig.id} · {fmtTime(sig.created_at)} · confidence{" "}
                      {sig.confidence !== null ? `${(sig.confidence * 100).toFixed(0)}%` : "insufficient data"}
                    </p>
                  </div>
                  <span className={`badge shrink-0 ${statusBadgeClass(sig.status)}`}>{sig.status}</span>
                </div>

                <button
                  className="mt-2 text-xs text-indigo-300"
                  onClick={() => setExpanded(open ? null : sig.id)}
                >
                  {open ? "Hide rationale" : "Show rationale"}
                </button>
                {open && rationalePreview(sig.rationale)}

                {pending && (
                  <div className="mt-3 flex items-center gap-2 border-t border-slate-800 pt-3">
                    <span className="mr-auto text-xs text-amber-300">
                      pending order #{pending.id} · {fmtNum(pending.quantity, 6)} {pending.symbol}
                    </span>
                    <button
                      disabled={busyOrder !== null}
                      onClick={() => act(pending, "reject")}
                      className="btn-danger px-3 py-1.5 text-xs"
                    >
                      {busyOrder === pending.id ? "…" : "Reject"}
                    </button>
                    <button
                      disabled={busyOrder !== null}
                      onClick={() => act(pending, "approve")}
                      className="btn-success px-3 py-1.5 text-xs"
                    >
                      {busyOrder === pending.id ? "…" : "Approve"}
                    </button>
                  </div>
                )}
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}
