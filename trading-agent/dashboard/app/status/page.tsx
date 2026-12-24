"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import {
  api,
  ApiError,
  getToken,
  type AuditEntry,
  type BusEvent,
  type SystemStatus,
} from "@/lib/api";
import { fmtTime } from "@/lib/format";

export default function StatusPage() {
  const [status, setStatus] = useState<SystemStatus | null>(null);
  const [audit, setAudit] = useState<AuditEntry[]>([]);
  const [events, setEvents] = useState<BusEvent[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [armed, setArmed] = useState<string | null>(null);
  const wsRef = useRef<WebSocket | null>(null);

  const load = useCallback(async () => {
    setError(null);
    try {
      const [s, a] = await Promise.all([api.status(), api.audit(30)]);
      setStatus(s);
      setAudit(a.entries);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : err instanceof Error ? err.message : "Load failed");
    }
  }, []);

  useEffect(() => {
    load();
    const timer = setInterval(load, 15_000);
    return () => clearInterval(timer);
  }, [load]);

  useEffect(() => {
    const token = getToken();
    if (!token) return;
    const ws = new WebSocket(api.wsUrl(token));
    wsRef.current = ws;
    ws.onmessage = (msg) => {
      try {
        const parsed = JSON.parse(msg.data) as BusEvent;
        if (parsed.type === "heartbeat") return;
        setEvents((prev) => [parsed, ...prev].slice(0, 30));
        load();
      } catch {
        // ignore malformed frames
      }
    };
    return () => {
      ws.close();
      wsRef.current = null;
    };
  }, [load]);

  async function run(key: string, fn: () => Promise<unknown>) {
    setBusy(key);
    setError(null);
    try {
      await fn();
      setArmed(null);
      await load();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : err instanceof Error ? err.message : "Action failed");
    } finally {
      setBusy(null);
    }
  }

  function confirmThen(key: string, fn: () => Promise<unknown>) {
    if (armed !== key) {
      setArmed(key);
      return;
    }
    run(key, fn);
  }

  return (
    <div className="space-y-4">
      <h1 className="text-lg font-semibold">System status &amp; controls</h1>

      {error && (
        <p className="rounded-xl border border-rose-500/40 bg-rose-500/10 px-3 py-2 text-sm text-rose-300">
          {error}
        </p>
      )}

      <section className="card space-y-3">
        {status ? (
          <>
            <div className="flex flex-wrap items-center gap-2 text-xs">
              <span
                className={`badge ${
                  status.kill_switch.engaged
                    ? "border-rose-500/40 bg-rose-500/15 text-rose-300"
                    : "border-emerald-500/30 bg-emerald-500/10 text-emerald-300"
                }`}
              >
                {status.kill_switch.engaged ? "EMERGENCY STOP ENGAGED" : "Kill switch off"}
              </span>
              <span className="badge border-slate-700 bg-slate-800 text-slate-300">
                run state: {status.run_state}
              </span>
              <span className="badge border-indigo-500/30 bg-indigo-500/10 text-indigo-300">
                mode: {status.execution_mode}
              </span>
            </div>
            {status.kill_switch.engaged && status.kill_switch.reason && (
              <p className="text-xs text-rose-300">reason: {status.kill_switch.reason}</p>
            )}
            <div className="grid grid-cols-2 gap-2 text-xs text-slate-400">
              <p>version: {status.version}</p>
              <p>env: {status.env ?? "—"}</p>
              <p>active mode: {status.active_mode}</p>
              <p>server time: {fmtTime(status.server_time)}</p>
            </div>
          </>
        ) : (
          <p className="text-sm text-slate-400">Loading…</p>
        )}
      </section>

      <section className="card space-y-3">
        <h2 className="text-sm font-semibold text-slate-200">Trading controls</h2>
        <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
          <button
            disabled={busy !== null}
            className="btn-success"
            onClick={() => run("start", () => api.setRunState("start"))}
          >
            START
          </button>
          <button
            disabled={busy !== null}
            className="btn-ghost"
            onClick={() => run("enable_signals", () => api.setRunState("enable_signals"))}
          >
            ENABLE SIGNALS
          </button>
          <button
            disabled={busy !== null}
            className="btn-ghost"
            onClick={() => run("pause", () => api.setRunState("pause"))}
          >
            PAUSE
          </button>
          <button
            disabled={busy !== null}
            className="btn-ghost"
            onClick={() => run("stop", () => api.setRunState("stop"))}
          >
            STOP
          </button>
        </div>

        <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
          <button
            disabled={busy !== null}
            className="btn-primary"
            onClick={() => run("manual", () => api.setMode("manual_approval"))}
          >
            MANUAL APPROVAL
          </button>
          <button
            disabled={busy !== null}
            className={armed === "autonomous" ? "btn-danger" : "btn-ghost"}
            onClick={() =>
              confirmThen("autonomous", () => api.setMode("autonomous", true, "enabled from dashboard"))
            }
          >
            {armed === "autonomous" ? "CONFIRM ENABLE AUTONOMOUS" : "ENABLE AUTONOMOUS"}
          </button>
        </div>

        <div className="border-t border-slate-800 pt-3">
          {status?.kill_switch.engaged ? (
            <button
              disabled={busy !== null}
              className="btn-ghost w-full"
              onClick={() =>
                confirmThen("release", () => api.setKillSwitch(false, "released from dashboard"))
              }
            >
              {armed === "release" ? "CONFIRM RELEASE KILL SWITCH" : "RELEASE KILL SWITCH"}
            </button>
          ) : (
            <button
              disabled={busy !== null}
              className={armed === "estop" ? "btn-danger w-full animate-pulse" : "btn-danger w-full"}
              onClick={() =>
                confirmThen("estop", () => api.setKillSwitch(true, "emergency stop from dashboard"))
              }
            >
              {armed === "estop" ? "CONFIRM EMERGENCY STOP" : "EMERGENCY STOP"}
            </button>
          )}
          <p className="mt-2 text-[11px] text-slate-500">
            Autonomous mode and emergency stop ask for a second tap. Every control action is written to the
            audit log.
          </p>
        </div>
      </section>

      <section className="card">
        <h2 className="mb-2 text-sm font-semibold text-slate-200">Live events</h2>
        {events.length === 0 ? (
          <p className="text-xs text-slate-500">Waiting for new signal / fill / close / alert events…</p>
        ) : (
          <ul className="space-y-1 text-[11px] text-slate-300">
            {events.map((ev, idx) => (
              <li key={idx} className="rounded-lg bg-slate-950/60 px-2 py-1">
                <span className="font-mono text-indigo-300">{ev.type}</span>{" "}
                <span className="text-slate-400">{fmtTime(ev.ts)}</span>
                <pre className="mt-0.5 overflow-x-auto whitespace-pre-wrap break-words text-slate-400">
                  {JSON.stringify(ev.data)}
                </pre>
              </li>
            ))}
          </ul>
        )}
      </section>

      <section className="card">
        <h2 className="mb-2 text-sm font-semibold text-slate-200">Audit log tail</h2>
        {audit.length === 0 ? (
          <p className="text-xs text-slate-500">No audit entries yet.</p>
        ) : (
          <ul className="divide-y divide-slate-800 text-[11px]">
            {audit.map((entry) => (
              <li key={entry.id} className="py-1.5">
                <p className="text-slate-300">
                  <span className="font-mono text-indigo-300">{entry.action}</span> · {entry.category} ·{" "}
                  {entry.actor}
                </p>
                <p className="text-slate-500">
                  {fmtTime(entry.ts)} {entry.reason ? `· ${entry.reason}` : ""}
                </p>
              </li>
            ))}
          </ul>
        )}
      </section>
    </div>
  );
}
