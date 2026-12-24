"use client";

import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { clearToken, getToken } from "@/lib/api";

const NAV = [
  { href: "/", label: "Overview", icon: "◧" },
  { href: "/signals", label: "Signals", icon: "⚡" },
  { href: "/positions", label: "Positions", icon: "◎" },
  { href: "/strategies", label: "Strategies", icon: "∑" },
  { href: "/status", label: "Status", icon: "⏻" },
];

export default function Shell({ children }: { children: React.ReactNode }) {
  const pathname = usePathname();
  const router = useRouter();
  const [ready, setReady] = useState(false);

  useEffect(() => {
    const token = getToken();
    if (!token && pathname !== "/login") {
      router.replace("/login");
      return;
    }
    setReady(true);
  }, [pathname, router]);

  if (pathname === "/login") {
    return <main className="mx-auto max-w-md px-4 py-10">{children}</main>;
  }

  if (!ready) {
    return (
      <main className="flex min-h-screen items-center justify-center text-sm text-slate-400">
        Loading…
      </main>
    );
  }

  return (
    <div className="mx-auto flex min-h-screen max-w-5xl flex-col pb-20 md:pb-6">
      <header className="sticky top-0 z-20 flex items-center justify-between border-b border-slate-800 bg-ink/90 px-4 py-3 backdrop-blur">
        <Link href="/" className="text-base font-semibold tracking-tight">
          Olamyad <span className="text-indigo-400">Agent</span>
        </Link>
        <nav className="hidden gap-1 md:flex">
          {NAV.map((item) => {
            const active = pathname === item.href;
            return (
              <Link
                key={item.href}
                href={item.href}
                className={`rounded-lg px-3 py-1.5 text-sm ${
                  active ? "bg-indigo-500/15 text-indigo-300" : "text-slate-300 hover:bg-slate-800"
                }`}
              >
                {item.label}
              </Link>
            );
          })}
        </nav>
        <button
          className="text-xs text-slate-400 hover:text-slate-200"
          onClick={() => {
            clearToken();
            router.replace("/login");
          }}
        >
          Log out
        </button>
      </header>

      <main className="flex-1 px-4 py-4">{children}</main>

      <nav className="fixed inset-x-0 bottom-0 z-20 grid grid-cols-5 border-t border-slate-800 bg-ink/95 backdrop-blur md:hidden">
        {NAV.map((item) => {
          const active = pathname === item.href;
          return (
            <Link
              key={item.href}
              href={item.href}
              className={`flex flex-col items-center gap-0.5 py-2 text-[10px] ${
                active ? "text-indigo-300" : "text-slate-400"
              }`}
            >
              <span className="text-base leading-none">{item.icon}</span>
              {item.label}
            </Link>
          );
        })}
      </nav>
    </div>
  );
}
