"use client";

import { useState } from "react";

export const SERIES = ["#338ced", "#e76624", "#00a888", "#d28e05"];
export const OTHER = "#5d6673";
const SURFACE = "#131922";
const GRID = "rgba(255,255,255,0.07)";
const AXIS = "#7d8996";

export interface Segment {
  key: string;
  value: number;
  color: string;
}

function niceMax(v: number) {
  if (v <= 0) return 1;
  const p = Math.pow(10, Math.floor(Math.log10(v)));
  const n = v / p;
  return (n <= 1 ? 1 : n <= 2 ? 2 : n <= 5 ? 5 : 10) * p;
}

function topRounded(x: number, y: number, w: number, h: number, r: number) {
  const rr = Math.min(r, w / 2, h);
  return `M${x},${y + h}V${y + rr}Q${x},${y} ${x + rr},${y}H${x + w - rr}Q${x + w},${y} ${x + w},${y + rr}V${y + h}Z`;
}

function Tooltip({ x, title, rows }: { x: number; title: string; rows: [string, string, string?][] }) {
  return (
    <div
      role="tooltip"
      className="pointer-events-none absolute top-0 z-10 rounded-lg border border-white/10 bg-[var(--tk-104)] px-3 py-2 text-[12px] shadow-lg"
      style={{ left: `${x}%`, transform: x > 60 ? "translateX(-105%)" : "translateX(5%)" }}
    >
      <div className="font-semibold text-[var(--tk-50)] mb-1">{title}</div>
      {rows.map(([label, value, color]) => (
        <div key={label} className="flex items-center gap-2 text-[var(--tk-47)]">
          {color && <span className="inline-block h-2 w-2 rounded-sm" style={{ background: color }} />}
          <span className="flex-1">{label}</span>
          <span className="font-mono text-[var(--tk-50)]">{value}</span>
        </div>
      ))}
    </div>
  );
}

/** Vertical bars, stacked when a column has several segments. */
export function ColumnChart({
  columns,
  height = 180,
  format = (v: number) => String(v),
  label,
}: {
  columns: { x: string; tick?: string; segments: Segment[] }[];
  height?: number;
  format?: (v: number) => string;
  label: string;
}) {
  const [hover, setHover] = useState<number | null>(null);
  const W = 640;
  const padL = 36;
  const padB = 22;
  const max = niceMax(Math.max(0, ...columns.map((c) => c.segments.reduce((a, s) => a + s.value, 0))));
  const plotH = height - padB - 6;
  const step = (W - padL) / Math.max(columns.length, 1);
  const barW = Math.max(2, Math.min(28, step - 2));
  const y = (v: number) => 6 + plotH - (v / max) * plotH;
  const ticks = [0, max / 2, max];
  return (
    <div className="relative" onMouseLeave={() => setHover(null)}>
      <svg viewBox={`0 0 ${W} ${height}`} className="w-full h-auto" role="img" aria-label={label}>
        {ticks.map((t) => (
          <g key={t}>
            <line x1={padL} x2={W} y1={y(t)} y2={y(t)} stroke={GRID} />
            <text x={padL - 6} y={y(t) + 4} textAnchor="end" fontSize="10" fill={AXIS}>
              {format(t)}
            </text>
          </g>
        ))}
        {columns.map((c, i) => {
          const x = padL + i * step + (step - barW) / 2;
          let acc = 0;
          const segs = c.segments.filter((s) => s.value > 0);
          return (
            <g key={c.x} opacity={hover === null || hover === i ? 1 : 0.55}>
              {segs.map((s, j) => {
                const top = y(acc + s.value);
                const bottom = y(acc);
                acc += s.value;
                const h = Math.max(0, bottom - top - (j > 0 ? 2 : 0));
                return j === segs.length - 1 ? (
                  <path key={s.key} d={topRounded(x, top, barW, h, 4)} fill={s.color} />
                ) : (
                  <rect key={s.key} x={x} y={top} width={barW} height={h} fill={s.color} />
                );
              })}
              {c.tick && (
                <text x={x + barW / 2} y={height - 6} textAnchor="middle" fontSize="10" fill={AXIS}>
                  {c.tick}
                </text>
              )}
              <rect
                x={padL + i * step}
                y={0}
                width={step}
                height={height - padB}
                fill="transparent"
                onMouseEnter={() => setHover(i)}
              />
            </g>
          );
        })}
        <line x1={padL} x2={W} y1={y(0)} y2={y(0)} stroke={AXIS} strokeOpacity={0.4} />
      </svg>
      {hover !== null && columns[hover] && (
        <Tooltip
          x={((padL + (hover + 0.5) * step) / W) * 100}
          title={columns[hover].x}
          rows={[
            ...columns[hover].segments.map((s) => [s.key, format(s.value), s.color] as [string, string, string]),
            ...(columns[hover].segments.length > 1
              ? [["Total", format(columns[hover].segments.reduce((a, s) => a + s.value, 0))] as [string, string]]
              : []),
          ]}
        />
      )}
    </div>
  );
}

/** One or two lines over days, with a crosshair tooltip and end labels. */
export function LineChart({
  xs,
  series,
  height = 170,
  format = (v: number) => String(v),
  label,
}: {
  xs: string[];
  series: { name: string; color: string; values: (number | null)[] }[];
  height?: number;
  format?: (v: number) => string;
  label: string;
}) {
  const [hover, setHover] = useState<number | null>(null);
  const W = 640;
  const padL = 36;
  const padR = series.length > 1 ? 44 : 12;
  const padB = 22;
  const all = series.flatMap((s) => s.values.filter((v): v is number => v !== null));
  const max = niceMax(Math.max(0, ...all));
  const plotH = height - padB - 8;
  const x = (i: number) => padL + (xs.length <= 1 ? (W - padL - padR) / 2 : (i / (xs.length - 1)) * (W - padL - padR));
  const y = (v: number) => 8 + plotH - (v / max) * plotH;
  const path = (vals: (number | null)[]) =>
    vals.reduce((d, v, i) => (v === null ? d : `${d}${d && vals[i - 1] !== null ? "L" : "M"}${x(i)},${y(v)}`), "");
  const tickEvery = Math.max(1, Math.ceil(xs.length / 6));
  // End labels: at each line's last point, pushed apart so two close lines
  // never print on top of each other.
  const ends = series
    .map((s, k) => {
      const lastI = s.values.map((v, i) => (v === null ? -1 : i)).filter((i) => i >= 0).pop();
      return lastI === undefined ? null : { k, x: x(lastI), y: y(s.values[lastI] as number) + 4 };
    })
    .filter((e): e is { k: number; x: number; y: number } => e !== null)
    .sort((a, b) => a.y - b.y);
  for (let i = 1; i < ends.length; i++) ends[i].y = Math.max(ends[i].y, ends[i - 1].y + 12);
  const endY = new Map(ends.map((e) => [e.k, e]));
  return (
    <div className="relative" onMouseLeave={() => setHover(null)}>
      <svg
        viewBox={`0 0 ${W} ${height}`}
        className="w-full h-auto"
        role="img"
        aria-label={label}
        onMouseMove={(e) => {
          const r = (e.currentTarget as SVGSVGElement).getBoundingClientRect();
          const px = ((e.clientX - r.left) / r.width) * W;
          const i = Math.round(((px - padL) / (W - padL - padR)) * (xs.length - 1));
          setHover(Math.max(0, Math.min(xs.length - 1, i)));
        }}
      >
        {[0, max / 2, max].map((t) => (
          <g key={t}>
            <line x1={padL} x2={W - padR} y1={y(t)} y2={y(t)} stroke={GRID} />
            <text x={padL - 6} y={y(t) + 4} textAnchor="end" fontSize="10" fill={AXIS}>
              {format(t)}
            </text>
          </g>
        ))}
        {xs.map((d, i) =>
          i % tickEvery === 0 ? (
            <text key={d} x={x(i)} y={height - 6} textAnchor="middle" fontSize="10" fill={AXIS}>
              {d.slice(5)}
            </text>
          ) : null
        )}
        {hover !== null && <line x1={x(hover)} x2={x(hover)} y1={8} y2={8 + plotH} stroke={AXIS} strokeOpacity={0.5} />}
        {series.map((s, k) => {
          const end = endY.get(k);
          return (
            <g key={s.name}>
              <path d={path(s.values)} fill="none" stroke={s.color} strokeWidth={2} strokeLinejoin="round" />
              {s.values.map((v, i) =>
                v !== null && (xs.length < 2 || hover === i) ? (
                  <circle key={i} cx={x(i)} cy={y(v)} r={4} fill={s.color} stroke={SURFACE} strokeWidth={2} />
                ) : null
              )}
              {series.length > 1 && end && (
                <text x={end.x + 6} y={end.y} fontSize="11" fill="#c9d1d9">
                  {s.name}
                </text>
              )}
            </g>
          );
        })}
      </svg>
      {hover !== null && xs[hover] && (
        <Tooltip
          x={(x(hover) / W) * 100}
          title={xs[hover]}
          rows={series.map((s) => [s.name, s.values[hover] === null ? "—" : format(s.values[hover] as number), s.color])}
        />
      )}
    </div>
  );
}

export function Legend({ items }: { items: { name: string; color: string }[] }) {
  return (
    <div className="flex flex-wrap gap-x-4 gap-y-1 text-[12px] text-[var(--tk-47)] mb-2">
      {items.map((i) => (
        <span key={i.name} className="inline-flex items-center gap-1.5">
          <span className="inline-block h-2.5 w-2.5 rounded-sm" style={{ background: i.color }} />
          {i.name}
        </span>
      ))}
    </div>
  );
}
