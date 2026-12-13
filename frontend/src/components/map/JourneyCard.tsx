"use client";

import Link from "next/link";
import { useQuery } from "@tanstack/react-query";
import { api } from "@/lib/api";
import { SeverityBadge } from "@/components/shared/severity-badge";

/**
 * Shows an event's correlated path across connected cameras.
 *
 * Renders nothing when there is no journey — which is the case for most
 * events, and is a normal outcome rather than an empty state worth showing.
 */
export function JourneyCard({ eventId, mapHref }: { eventId: string; mapHref?: string }) {
  const { data, isLoading } = useQuery({
    queryKey: ["journey", eventId],
    // Fetched on demand rather than eagerly for every row in a feed: at mall
    // volumes an eager fetch per event would be hundreds of requests to
    // usually answer "no journey".
    queryFn: () => api.getEventJourney(eventId),
  });

  if (isLoading || !data?.has_journey) return null;

  return (
    <section className="rounded-lg border border-[var(--tk-14)] bg-[var(--tk-16)] p-4">
      <div className="flex items-center justify-between gap-3">
        <h3 className="font-heading text-sm font-semibold text-[var(--tk-1)]">
          Seen on connected cameras
        </h3>
        {mapHref && (
          <Link href={mapHref} className="text-xs text-[var(--tk-5)] hover:underline">
            Show on map
          </Link>
        )}
      </div>
      <p className="mt-1 text-xs text-[var(--tk-13)]">{data.summary}</p>

      <ol className="mt-3 space-y-0">
        {data.steps.map((step, i) => (
          <li key={step.event_id} className="flex gap-3">
            <div className="flex flex-col items-center">
              <span
                className={`mt-1.5 h-2 w-2 shrink-0 rounded-full ${
                  step.is_seed ? "bg-[var(--tk-5)]" : "bg-[var(--tk-21)]"
                }`}
              />
              {i < data.steps.length - 1 && (
                <span className="my-1 w-px flex-1 bg-[var(--tk-14)]" />
              )}
            </div>
            <div className="flex-1 pb-3">
              <div className="flex flex-wrap items-center gap-2">
                <span className="font-mono text-xs text-[var(--tk-12)]">{i + 1}</span>
                <span className="text-sm text-[var(--tk-1)]">{step.camera_name}</span>
                {step.is_seed && <span className="text-xs text-[var(--tk-5)]">this event</span>}
                <SeverityBadge severity={step.severity} />
                <span className="font-mono text-xs text-[var(--tk-12)]">
                  {new Date(step.timestamp).toLocaleTimeString("en-IN", {
                    hour: "2-digit",
                    minute: "2-digit",
                  })}
                </span>
              </div>
              {(step.via || step.appearance_score != null) && (
                <div className="mt-0.5 text-xs text-[var(--tk-12)]">
                  {step.via && <>via {step.via}</>}
                  {step.via && step.appearance_score != null && " · "}
                  {step.appearance_score != null && (
                    <>clothing match {Math.round(step.appearance_score * 100)}%</>
                  )}
                </div>
              )}
            </div>
          </li>
        ))}
      </ol>

      {/* The caveat travels with the feature. Without it a timeline like the
          one above reads as "we tracked this person", which is a claim the
          system cannot make and deliberately does not make. */}
      <p className="mt-1 border-t border-[var(--tk-14)] pt-3 text-xs text-[var(--tk-12)]">
        Linked by camera location and timing
        {data.steps.some((s) => s.appearance_score != null) ? ", plus clothing similarity" : " only"} — no
        face recognition is used, so this may or may not be the same person.
      </p>
    </section>
  );
}
