"use client";

import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { api } from "@/lib/api";
import { Skeleton } from "@/components/ui/Skeleton";
import { ActivityRow } from "@/components/v2/ActivityRow";

const FILTERS = ["all", "low", "medium", "high", "critical"] as const;

export default function ActivityPageV2() {
  const [openOnly,setOpenOnly]=useState(false);
  const [filter, setFilter] = useState<(typeof FILTERS)[number]>("all");
  const [typed, setTyped] = useState("");
  const [search, setSearch] = useState("");
  useEffect(() => {
    const t = setTimeout(() => setSearch(typed.trim()), 350);
    return () => clearTimeout(t);
  }, [typed]);

  const { data: cameras } = useQuery({ queryKey: ["cameras"], queryFn: () => api.getCameras() });
  const { data: eventsData, isLoading, isError, error } = useQuery({
    queryKey: ["events", "activity", filter, openOnly, search],
    queryFn: () =>
      api.getEvents({
        per_page: "50",
        status: openOnly ? "open" : undefined,
        search: search || undefined,
        ...(filter !== "all" && { severity: filter }),
      }),
    refetchInterval: 10000,
  });

  const cameraName = (id: string) => cameras?.find((c) => c.id === id)?.name ?? "Unknown camera";

  return (
    <div className="max-w-[1040px] mx-auto px-12 pt-12 pb-20">
      <div className="text-[28px] font-bold tracking-tight mb-6">Activity</div>
      <input
        type="search"
        value={typed}
        onChange={(e) => setTyped(e.target.value)}
        placeholder='Search events: van gate, "loading dock", ladder -dog'
        aria-label="Search events"
        className="w-full mb-4 px-4 py-2.5 rounded-[10px] text-[13px] bg-[oklch(15%_0.015_265)] border border-[oklch(22%_0.015_265)] focus:border-[oklch(85%_0.16_84)] outline-none transition-colors"
      />
      <div className="flex flex-wrap gap-2 mb-6">
        <button aria-pressed={openOnly} className="nw-btn" onClick={()=>setOpenOnly(!openOnly)}>{openOnly?"✓ Open only":"Open only"}</button>
        {FILTERS.map((f) => (
          <button
            key={f}
            onClick={() => setFilter(f)}
            className={`text-[12px] font-semibold px-3 py-1.5 rounded-full ${
              filter === f
                ? "bg-[oklch(85%_0.16_84)] text-[oklch(18%_0.02_84)]"
                : "bg-[oklch(15%_0.015_265)] text-[oklch(72%_0.01_265)]"
            }`}
          >
            {f}
          </button>
        ))}
      </div>
      {isLoading ? (
        <Skeleton className="h-96 w-full" />
      ) : isError ? (
        <div className="p-6 text-sm text-center text-[oklch(70.4%_0.191_22.216)] border border-[oklch(70.4%_0.191_22.216)] rounded-[14px] bg-[oklch(18%_0.2_22)]">
          Failed to load events: {error?.message || "Unknown error"}
        </div>
      ) : (
        <div className="flex flex-col border border-[oklch(22%_0.015_265)] rounded-[14px] overflow-hidden">
          {(eventsData?.events ?? []).length > 0 ? (
            eventsData!.events.map((ev) => <ActivityRow key={ev.id} event={ev} cameraName={cameraName(ev.camera_id)} />)
          ) : (
            <div className="p-6 text-sm text-[oklch(55%_0.01_265)] text-center">{search ? `No events match "${search}".` : "No events match this filter."}</div>
          )}
        </div>
      )}
    </div>
  );
}
