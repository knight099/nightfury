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
      <p className="text-xs text-[var(--tk-22)] mt-1">
        Within {data.window_minutes} minutes at this site · {data.people}{" "}
        {data.people === 1 ? "person" : "people"} described in this event
      </p>

      {data.trail.length > 1 && (
        <ol className="flex flex-wrap items-center gap-2 mt-4 text-[12.5px]">
          {data.trail.map((t, i) => (
            <li key={t.event_id} className="flex items-center gap-2">
              {i > 0 && <span className="text-[var(--tk-82)]">→</span>}
              <Link
                href={`/app/activity/${t.event_id}`}
                className={`px-2 py-1 rounded-md border ${
                  t.seed
                    ? "border-[var(--tk-26)] text-[var(--tk-83)]"
                    : "border-[var(--tk-45)] text-[var(--tk-69)] hover:border-[var(--tk-84)]"
                }`}
              >
                {t.camera_name} · {time(t.timestamp)}
              </Link>
            </li>
          ))}
        </ol>
      )}

      {data.matches.length === 0 ? (
        <p className="text-sm text-[var(--tk-85)] mt-4">No one similar-looking in that window.</p>
      ) : (
        <div className="grid grid-cols-2 md:grid-cols-3 xl:grid-cols-4 gap-3 mt-4">
          {data.matches.map((m) => (
            <Link
              key={m.event_id}
              href={`/app/activity/${m.event_id}`}
              className="block rounded-lg overflow-hidden border border-[var(--tk-45)] hover:border-[var(--tk-84)] bg-[var(--tk-24)]"
            >
              {m.snapshot_url ? (
                // eslint-disable-next-line @next/next/no-img-element
                <img src={m.snapshot_url} alt={`${m.camera_name} snapshot`} className="w-full aspect-video object-cover" />
              ) : (
                <div className="w-full aspect-video bg-[var(--tk-86)]" />
              )}
              <div className="p-2.5">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-[13px] text-[var(--tk-87)] truncate">{m.camera_name}</span>
                  <Pill tone={m.strength === "strong" ? "green" : "amber"}>
                    {m.strength === "strong" ? "Strong" : "Possible"} {Math.round(m.score * 100)}%
                  </Pill>
                </div>
                <div className="text-[11.5px] text-[var(--tk-22)] mt-1">
                  {time(m.timestamp)}
                  {m.same_camera ? " · same camera" : m.adjacent ? " · connected camera" : ""}
                </div>
              </div>
            </Link>
          ))}
        </div>
      )}

      <p className="mt-4 border-t border-[var(--tk-45)] pt-3 text-xs text-[var(--tk-22)]">{data.caveat}</p>
    </section>
  );
}
