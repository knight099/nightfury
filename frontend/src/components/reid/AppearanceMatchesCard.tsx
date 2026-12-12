"use client";

import Link from "next/link";
import { useQuery } from "@tanstack/react-query";
import { api } from "@/lib/api";
import { Pill } from "@/components/v2/ui";

const time = (t: string) =>
  new Date(t).toLocaleTimeString("en-IN", { hour: "2-digit", minute: "2-digit" });

/**
 * Other events at this site with someone who looks like someone here.
 *
 * Renders nothing when re-identification is off or the event has no people
 * described. Scores are appearance similarity, so the snapshots are shown
 * next to every match: the operator decides, not the score.
 */
export function AppearanceMatchesCard({ eventId }: { eventId: string }) {
  const { data } = useQuery({
    queryKey: ["appearance-matches", eventId],
    queryFn: () => api.getAppearanceMatches(eventId),
  });
  if (!data?.enabled || data.people === 0) return null;

  return (
    <section className="nw-panel p-6">
      <div className="text-base font-bold">Similar-looking people on other cameras</div>
      <p className="text-xs text-[oklch(55%_0.01_265)] mt-1">
        Within {data.window_minutes} minutes at this site · {data.people}{" "}
        {data.people === 1 ? "person" : "people"} described in this event
      </p>

      {data.trail.length > 1 && (
        <ol className="flex flex-wrap items-center gap-2 mt-4 text-[12.5px]">
          {data.trail.map((t, i) => (
            <li key={t.event_id} className="flex items-center gap-2">
              {i > 0 && <span className="text-[oklch(45%_0.01_265)]">→</span>}
              <Link
                href={`/app/activity/${t.event_id}`}
                className={`px-2 py-1 rounded-md border ${
                  t.seed
                    ? "border-[oklch(85%_0.16_84)] text-[oklch(88%_0.12_84)]"
                    : "border-[oklch(24%_0.02_265)] text-[oklch(85%_0.005_265)] hover:border-[oklch(40%_0.02_265)]"
                }`}
              >
                {t.camera_name} · {time(t.timestamp)}
              </Link>
            </li>
          ))}
        </ol>
      )}

      {data.matches.length === 0 ? (
        <p className="text-sm text-[oklch(70%_0.01_265)] mt-4">No one similar-looking in that window.</p>
      ) : (
        <div className="grid grid-cols-2 md:grid-cols-3 xl:grid-cols-4 gap-3 mt-4">
          {data.matches.map((m) => (
            <Link
              key={m.event_id}
              href={`/app/activity/${m.event_id}`}
              className="block rounded-lg overflow-hidden border border-[oklch(24%_0.02_265)] hover:border-[oklch(40%_0.02_265)] bg-[oklch(15%_0.015_265)]"
            >
              {m.snapshot_url ? (
                // eslint-disable-next-line @next/next/no-img-element
                <img src={m.snapshot_url} alt={`${m.camera_name} snapshot`} className="w-full aspect-video object-cover" />
              ) : (
                <div className="w-full aspect-video bg-[oklch(12%_0.01_265)]" />
              )}
              <div className="p-2.5">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-[13px] text-[oklch(92%_0.005_265)] truncate">{m.camera_name}</span>
                  <Pill tone={m.strength === "strong" ? "green" : "amber"}>
                    {m.strength === "strong" ? "Strong" : "Possible"} {Math.round(m.score * 100)}%
                  </Pill>
                </div>
                <div className="text-[11.5px] text-[oklch(55%_0.01_265)] mt-1">
                  {time(m.timestamp)}
                  {m.same_camera ? " · same camera" : m.adjacent ? " · connected camera" : ""}
                </div>
              </div>
            </Link>
          ))}
        </div>
      )}

      <p className="mt-4 border-t border-[oklch(24%_0.02_265)] pt-3 text-xs text-[oklch(55%_0.01_265)]">{data.caveat}</p>
    </section>
  );
}
