"use client";

import type { EquityPoint } from "@/lib/api";
import { fmtNum, fmtTime } from "@/lib/format";

export default function EquityCurve({ points }: { points: EquityPoint[] }) {
  const values = points
    .map((p) => p.equity)
    .filter((v): v is number => v !== null && v !== undefined && Number.isFinite(v));

  if (values.length < 2) {
    return (
      <div className="flex h-32 items-center justify-center rounded-xl border border-dashed border-slate-700 text-xs text-slate-500">
        Equity curve appears after the first closed trade.
      </div>
    );
  }

  const width = 320;
  const height = 120;
  const pad = 6;
  const min = Math.min(...values);
  const max = Math.max(...values);
  const span = max - min || 1;
  const stepX = (width - pad * 2) / (values.length - 1);
  const coords = values.map((v, i) => {
    const x = pad + i * stepX;
    const y = height - pad - ((v - min) / span) * (height - pad * 2);
    return `${x.toFixed(2)},${y.toFixed(2)}`;
  });
  const line = `M ${coords.join(" L ")}`;
  const area = `${line} L ${(width - pad).toFixed(2)},${height - pad} L ${pad},${height - pad} Z`;
  const up = values[values.length - 1] >= values[0];

  return (
    <div>
      <svg
        viewBox={`0 0 ${width} ${height}`}
        className="h-32 w-full"
        preserveAspectRatio="none"
        role="img"
        aria-label="Equity curve"
      >
        <path d={area} fill={up ? "rgba(16,185,129,0.12)" : "rgba(244,63,94,0.12)"} />
        <path
          d={line}
          fill="none"
          stroke={up ? "#34d399" : "#fb7185"}
          strokeWidth="2"
          strokeLinejoin="round"
          strokeLinecap="round"
          vectorEffect="non-scaling-stroke"
        />
      </svg>
      <div className="mt-1 flex justify-between text-[10px] text-slate-500">
        <span>{fmtTime(points[0]?.ts)}</span>
        <span>
          {fmtNum(min)} – {fmtNum(max)}
        </span>
        <span>{fmtTime(points[points.length - 1]?.ts)}</span>
      </div>
    </div>
  );
}
