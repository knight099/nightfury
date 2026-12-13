"use client";

import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { api } from "@/lib/api";
import type { Analytics } from "@/types";
import { Skeleton } from "@/components/ui/Skeleton";
import { ColumnChart, Legend, LineChart, OTHER, SERIES } from "@/components/v2/charts";

const RANGES = [7, 30, 90] as const;

function label(t: string) {
  return t.replaceAll("_", " ");
}

function days(from: number): string[] {
  const out: string[] = [];
  const now = new Date();
  for (let i = from - 1; i >= 0; i--) {
    const d = new Date(now.getTime() - i * 86400000);
    out.push(d.toISOString().slice(0, 10));
  }
  return out;
}

function Panel({ title, note, children }: { title: string; note?: string; children: React.ReactNode }) {
  return (
    <section className="nw-panel p-5">
      <h2 className="font-semibold text-[15px]">{title}</h2>
      {note && <p className="!mt-1 mb-3">{note}</p>}
      <div className="mt-3">{children}</div>
    </section>
  );
}

function Stat({ label, value, sub }: { label: string; value: string; sub?: string }) {
  return (
    <div className="nw-panel p-5">
      <div className="text-[12px] text-[var(--tk-47)]">{label}</div>
      <div className="text-[28px] font-bold tracking-tight mt-1">{value}</div>
      {sub && <div className="text-[12px] text-[var(--tk-48)] mt-1">{sub}</div>}
    </div>
  );
}

function View({ data }: { data: Analytics }) {
  const [table, setTable] = useState(false);
  const xs = useMemo(() => days(data.days), [data.days]);

  const types = useMemo(() => {
    const totals = new Map<string, number>();
    data.by_day.forEach((d) => totals.set(d.event_type, (totals.get(d.event_type) ?? 0) + d.count));
    return [...totals.entries()].sort((a, b) => b[1] - a[1]).map(([t]) => t);
  }, [data.by_day]);
  const shown = types.slice(0, 4);
  const colorOf = (t: string) => (shown.includes(t) ? SERIES[shown.indexOf(t)] : OTHER);
  const legend = [
    ...shown.map((t) => ({ name: label(t), color: colorOf(t) })),
    ...(types.length > 4 ? [{ name: "other", color: OTHER }] : []),
  ];

  const perDay = xs.map((day) => {
    const rows = data.by_day.filter((d) => d.day === day);
    const segs = shown.map((t) => ({
      key: label(t),
      value: rows.find((r) => r.event_type === t)?.count ?? 0,
      color: colorOf(t),
    }));
    const other = rows.filter((r) => !shown.includes(r.event_type)).reduce((a, r) => a + r.count, 0);
    if (types.length > 4) segs.push({ key: "other", value: other, color: OTHER });
    return { x: day, tick: undefined as string | undefined, segments: segs };
  });
  const tickEvery = Math.max(1, Math.ceil(perDay.length / 6));
  perDay.forEach((c, i) => (c.tick = i % tickEvery === 0 ? c.x.slice(5) : undefined));

  const reviewed = data.review.reduce((a, r) => a + r.reviewed, 0);
  const rejected = data.review.reduce((a, r) => a + r.rejected, 0);
  const busiest = data.by_hour.reduce((a, h) => (h.count > a.count ? h : a), { hour: 0, count: 0 });
  const peak = data.occupancy.reduce((a, o) => Math.max(a, o.peak), 0);
  const byDayMap = (rows: { day: string }[]) => new Map(rows.map((r) => [r.day, r]));
  const review = byDayMap(data.review) as Map<string, Analytics["review"][number]>;
  const foot = byDayMap(data.footfall) as Map<string, Analytics["footfall"][number]>;
  const occ = byDayMap(data.occupancy) as Map<string, Analytics["occupancy"][number]>;
  const maxCam = Math.max(1, ...data.top_cameras.map((c) => c.count));
  const pct = (v: number) => `${Math.round(v)}%`;

  return (
    <>
      <div className="grid grid-cols-2 lg:grid-cols-4 gap-4 mb-6">
        <Stat label="Events" value={data.total_events.toLocaleString()} sub={`last ${data.days} days`} />
        <Stat
          label="False alarms"
          value={reviewed ? pct((rejected / reviewed) * 100) : "—"}
          sub={reviewed ? `${rejected} of ${reviewed} reviewed` : "nothing reviewed yet"}
        />
        <Stat
          label="Busiest hour"
          value={busiest.count ? `${String(busiest.hour).padStart(2, "0")}:00` : "—"}
          sub={busiest.count ? `${busiest.count} events · ${data.timezone}` : undefined}
        />
        <Stat label="Most people at once" value={peak ? `~${peak}` : "—"} sub="estimate, all cameras" />
      </div>

      <div className="grid lg:grid-cols-2 gap-4">
        <Panel title="Events per day">
          {data.total_events ? (
            <>
              <Legend items={legend} />
              <ColumnChart columns={perDay} label="Events per day by type" />
              <button className="nw-text mt-2 text-[12px]" onClick={() => setTable(!table)}>
                {table ? "Hide table" : "View as table"}
              </button>
              {table && (
                <table className="w-full mt-2 text-[12px]">
                  <thead>
                    <tr className="text-left text-[var(--tk-48)]">
                      <th className="py-1">Day</th>
                      {legend.map((l) => (
                        <th key={l.name} className="py-1 text-right">{l.name}</th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {perDay.filter((c) => c.segments.some((s) => s.value)).map((c) => (
                      <tr key={c.x} className="border-t border-white/5">
                        <td className="py-1 font-mono">{c.x}</td>
                        {c.segments.map((s) => (
                          <td key={s.key} className="py-1 text-right font-mono">{s.value}</td>
                        ))}
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </>
          ) : (
            <p>No events in this range.</p>
          )}
        </Panel>

        <Panel title="Time of day" note={`Events by hour, ${data.timezone}.`}>
          <ColumnChart
            label="Events by hour of day"
            columns={data.by_hour.map((h) => ({
              x: `${String(h.hour).padStart(2, "0")}:00`,
              tick: h.hour % 4 === 0 ? String(h.hour).padStart(2, "0") : undefined,
              segments: [{ key: "Events", value: h.count, color: SERIES[0] }],
            }))}
          />
        </Panel>

        <Panel title="Busiest cameras">
          {data.top_cameras.length ? (
            <div className="space-y-2">
              {data.top_cameras.map((c) => (
                <div key={c.camera_id} className="flex items-center gap-3 text-[13px]">
                  <span className="w-36 truncate text-[var(--tk-49)]" title={c.camera_name}>{c.camera_name}</span>
                  <span className="flex-1 h-3">
                    <span
                      className="block h-3 rounded-r"
                      style={{ width: `${(c.count / maxCam) * 100}%`, background: SERIES[0] }}
                    />
                  </span>
                  <span className="w-12 text-right font-mono text-[var(--tk-50)]">{c.count}</span>
                </div>
              ))}
            </div>
          ) : (
            <p>No events in this range.</p>
          )}
        </Panel>

        <Panel title="False-alarm rate" note="Share of reviewed events marked as false alarms, per day.">
          {reviewed ? (
            <LineChart
              label="False alarm rate per day"
              xs={xs}
              format={pct}
              series={[
                {
                  name: "False alarms",
                  color: SERIES[1],
                  values: xs.map((d) => {
                    const r = review.get(d);
                    return r && r.reviewed ? (r.rejected / r.reviewed) * 100 : null;
                  }),
                },
              ]}
            />
          ) : (
            <p>Mark events as correct or false alarm on the Activity page to see this.</p>
          )}
        </Panel>

        <Panel title="Footfall" note={data.estimate_caveat}>
          {data.footfall.length ? (
            <>
              <Legend items={[{ name: "In", color: SERIES[2] }, { name: "Out", color: SERIES[3] }]} />
              <LineChart
                label="Footfall in and out per day"
                xs={xs}
                series={[
                  { name: "In", color: SERIES[2], values: xs.map((d) => foot.get(d)?.count_in ?? null) },
                  { name: "Out", color: SERIES[3], values: xs.map((d) => foot.get(d)?.count_out ?? null) },
                ]}
              />
            </>
          ) : (
            <p>Draw a counting line on a camera to count people walking past.</p>
          )}
        </Panel>

        <Panel title="Occupancy" note="Most people seen at once in any camera's view, per day (estimate).">
          {data.occupancy.length ? (
            <LineChart
              label="Peak people per day"
              xs={xs}
              series={[{ name: "Peak", color: SERIES[0], values: xs.map((d) => occ.get(d)?.peak ?? null) }]}
            />
          ) : (
            <p>Turn on “occupancy count” or “crowd spike” for a camera to see this.</p>
          )}
        </Panel>
      </div>
    </>
  );
}

export default function AnalyticsPage() {
  const [range, setRange] = useState<(typeof RANGES)[number]>(30);
  const { data, isLoading, isError, error } = useQuery({
    queryKey: ["analytics", range],
    queryFn: () => api.getAnalytics(range),
  });
  return (
    <div className="nw-page">
      <div className="flex flex-wrap items-center justify-between gap-3 mb-6">
        <h1 className="text-[28px] font-bold tracking-tight">Analytics</h1>
        <div className="flex gap-2" role="group" aria-label="Date range">
          {RANGES.map((r) => (
            <button
              key={r}
              className={`nw-btn ${range === r ? "!border-[var(--tk-51)] !text-[var(--tk-52)]" : ""}`}
              aria-pressed={range === r} onClick={() => setRange(r)}>
              {r} days
            </button>
          ))}
        </div>
      </div>
      {isLoading ? (
        <div className="grid lg:grid-cols-2 gap-4">
          {Array.from({ length: 4 }).map((_, i) => (
            <Skeleton key={i} className="h-56 w-full" />
          ))}
        </div>
      ) : isError ? (
        <div role="alert" className="nw-panel p-6 text-[var(--tk-53)]">
          Could not load analytics: {(error as Error)?.message}
        </div>
      ) : data ? (
        <View data={data} />
      ) : null}
    </div>
  );
}
