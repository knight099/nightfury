import Link from "next/link";
import type { Event } from "@/types";
import { when } from "@/lib/when";

const severityColor: Record<Event["severity"], string> = {
  low: "oklch(79.2% 0.209 151.711)",
  medium: "oklch(82.8% 0.189 84.429)",
  high: "oklch(82.8% 0.189 84.429)",
  critical: "oklch(70.4% 0.191 22.216)",
};

export function ActivityRow({ event, cameraName }: { event: Event; cameraName: string }) {
  const color = severityColor[event.severity];
  return (
    <Link
      href={`/app/activity/${event.id}`}
      className="flex items-center gap-3.5 px-[18px] py-3.5 border-b border-[var(--tk-78)] bg-[var(--tk-58)] hover:bg-[var(--tk-24)] transition-colors"
    >
      <div
        className="text-[11.5px] font-semibold px-2.5 py-1 rounded-md whitespace-nowrap flex-shrink-0 capitalize"
        style={{ color, backgroundColor: `color-mix(in oklab, ${color} 16%, transparent)` }}
      >
        {event.severity}
      </div>
      <div className="flex-1 min-w-0">
        <div className="text-[13px] text-[var(--tk-25)]">{event.description}</div>
        <div className="text-[11.5px] text-[var(--tk-22)] mt-0.5">
          {cameraName} · {when(event.timestamp)}
        </div>
      </div>
    </Link>
  );
}
