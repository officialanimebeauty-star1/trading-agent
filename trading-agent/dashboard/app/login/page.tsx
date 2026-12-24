"use client";

import { useRouter } from "next/navigation";
import { useState } from "react";
import { api, ApiError, getToken, setToken } from "@/lib/api";

export default function LoginPage() {
  const router = useRouter();
  const [token, setTokenValue] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function onSubmit(event: React.FormEvent) {
    event.preventDefault();
    setError(null);
    const trimmed = token.trim();
    if (!trimmed) {
      setError("Enter the API token.");
      return;
    }
    setBusy(true);
    setToken(trimmed);
    try {
      await api.status();
      router.replace("/");
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        setError("That token was rejected (401). Check API_TOKEN on the API.");
      } else if (err instanceof Error) {
        setError(err.message);
      } else {
        setError("Login failed.");
      }
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="card space-y-4">
      <div>
        <h1 className="text-xl font-semibold">Olamyad Agent</h1>
        <p className="mt-1 text-sm text-slate-400">
          Sign in with the API token (the <code className="text-slate-300">API_TOKEN</code>{" "}
          configured on the API server).
        </p>
      </div>
      {getToken() && (
        <p className="rounded-lg border border-slate-700 bg-slate-800/60 px-3 py-2 text-xs text-slate-300">
          A token is already saved on this device. Enter a new one to replace it.
        </p>
      )}
      <form onSubmit={onSubmit} className="space-y-3">
        <label className="block text-sm">
          <span className="text-slate-300">API token</span>
          <input
            type="password"
            autoComplete="off"
            value={token}
            onChange={(e) => setTokenValue(e.target.value)}
            className="mt-1 w-full rounded-xl border border-slate-700 bg-slate-950 px-3 py-2 text-sm outline-none focus:border-indigo-500"
            placeholder="paste token"
          />
        </label>
        {error && (
          <p className="rounded-lg border border-rose-500/40 bg-rose-500/10 px-3 py-2 text-xs text-rose-300">
            {error}
          </p>
        )}
        <button type="submit" disabled={busy} className="btn-primary w-full">
          {busy ? "Checking…" : "Sign in"}
        </button>
      </form>
    </div>
  );
}
