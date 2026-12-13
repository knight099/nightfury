"use client";

import { useState } from "react";

export interface Range {
  start: Date;
  end: Date;
}

export function presetRanges(): Record<string, () => Range> {
  const now = new Date();
  return {
    "Last night": () => {
      const end = new Date(now);
      end.setHours(7, 0, 0, 0);
      const start = new Date(end);
      start.setDate(start.getDate() - 1);
      start.setHours(22, 0, 0, 0);
      return { start, end };
    },
    Today: () => {
      const start = new Date(now);
      start.setHours(7, 0, 0, 0);
      return { start, end: now };
    },
    "This week": () => {
      const start = new Date(now);
      start.setDate(start.getDate() - 7);
      return { start, end: now };
    },
  };
}

export function RangePicker({ onRange }: { onRange: (r: Range) => void }) {
  const [start, setStart] = useState("");
  const [end, setEnd] = useState("");
  const presets = presetRanges();

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap gap-2">
        {Object.entries(presets).map(([label, fn]) => (
          <button
            key={label}
            onClick={() => onRange(fn())}
            className="rounded-md border border-[var(--tk-14)] bg-[var(--tk-6)] px-3 py-1.5 text-sm text-[var(--tk-1)] hover:border-[var(--tk-5)] transition-colors"
          >
            {label}
          </button>
        ))}
      </div>
      <div className="flex gap-2 items-end flex-wrap">
        <label className="flex flex-col text-xs text-[var(--tk-13)]">
          Start
          <input
            type="datetime-local"
            value={start}
            onChange={(e) => setStart(e.target.value)}
            className="mt-1 rounded-md border border-[var(--tk-14)] bg-[var(--tk-17)] px-2 py-1 text-sm text-[var(--tk-1)] focus:border-[var(--tk-5)] outline-none"
          />
        </label>
        <label className="flex flex-col text-xs text-[var(--tk-13)]">
          End
          <input
            type="datetime-local"
            value={end}
            onChange={(e) => setEnd(e.target.value)}
            className="mt-1 rounded-md border border-[var(--tk-14)] bg-[var(--tk-17)] px-2 py-1 text-sm text-[var(--tk-1)] focus:border-[var(--tk-5)] outline-none"
          />
        </label>
        <button
          disabled={!start || !end}
          onClick={() =>
            onRange({ start: new Date(start), end: new Date(end) })
          }
          className="glass-btn rounded-md bg-[var(--tk-5)]/80 px-3 py-1.5 text-sm text-white hover:bg-[var(--tk-15)] disabled:opacity-50 transition-colors"
        >
          Generate
        </button>
      </div>
    </div>
  );
}
