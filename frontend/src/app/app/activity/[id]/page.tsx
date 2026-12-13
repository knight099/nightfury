"use client";

import { useState, useEffect } from "react";
import { useParams, useRouter } from "next/navigation";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { Play, ChevronDown } from "lucide-react";
import { api } from "@/lib/api";
import { useAuthStore } from "@/lib/store";
import { useChatContextStore } from "@/lib/chatContext";
import { JourneyCard } from "@/components/map/JourneyCard";
import { AppearanceMatchesCard } from "@/components/reid/AppearanceMatchesCard";
import { Skeleton } from "@/components/ui/Skeleton";
import { Page, Card, ErrorBox, Btn, BackLink, Pill, inputClass } from "@/components/v2/ui";
import type { Event } from "@/types";

const severityTone: Record<Event["severity"], "green" | "amber" | "red"> = {
  low: "green",
  medium: "amber",
  high: "amber",
  critical: "red",
};

const STATUSES = ["new", "acknowledged", "resolved", "dismissed"] as const;

export default function EventDetailPageV2() {
  const params = useParams<{ id: string }>();
  const router = useRouter();
  const queryClient = useQueryClient();
  const { user } = useAuthStore();
  const canFeedback = user?.role !== "viewer";

  const [showClip, setShowClip] = useState(false);
  const [reclassifyOpen, setReclassifyOpen] = useState(false);
  const [reclassifyLabel, setReclassifyLabel] = useState("");

  const id = params?.id;
  const setEventContext = useChatContextStore((s) => s.setEventContext);

  useEffect(() => {
    if (!id) return;
    setEventContext(id);
    return () => setEventContext(null);
  }, [id, setEventContext]);

  const { data: event, isLoading, error } = useQuery({
    queryKey: ["event", id],
    queryFn: () => api.getEvent(id as string),
    enabled: !!id,
    retry: false,
  });

  useEffect(() => {
    if (error && /401/.test(error.message)) router.replace("/login");
  }, [error, router]);

  const invalidate = () => {
    queryClient.invalidateQueries({ queryKey: ["event", id] });
    queryClient.invalidateQueries({ queryKey: ["events"] });
  };

  const feedbackMutation = useMutation({
    mutationFn: ({ feedback, label }: { feedback: string; label?: string }) =>
      api.submitFeedback(id as string, feedback, label),
    onSuccess: () => {
      invalidate();
      setReclassifyOpen(false);
      setReclassifyLabel("");
    },
  });

  // Incident status is kept strictly orthogonal to the detection-quality
  // feedback above — one is "what should the operator do about this", the
  // other is "did the model get it right". Do not merge them.
  const statusMutation = useMutation({
    mutationFn: (status: string) => api.setEventStatus(id as string, status),
    onSuccess: invalidate,
  });

  const { data: sirenData } = useQuery({
    queryKey: ["event-sirens", id],
    queryFn: () => api.getEventSirens(id as string),
    enabled: !!id && canFeedback,
    retry: false,
  });
  const sirens = sirenData?.sirens ?? [];

  const sirenMutation = useMutation({
    mutationFn: (output: string) => api.soundSiren(id as string, output),
  });

  if (isLoading) {
    return (
      <Page>
        <BackLink href="/app/activity" label="Back to activity" />
        <Skeleton className="h-8 w-64 mb-5" />
        <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
          <Skeleton className="md:col-span-2 w-full aspect-video rounded-[14px]" />
          <Card className="space-y-3">
            {Array.from({ length: 6 }).map((_, i) => (
              <Skeleton key={i} className="h-4 w-full" />
            ))}
          </Card>
        </div>
      </Page>
    );
  }

  if (error) {
    const is404 = /404/.test(error.message) || /not found/i.test(error.message);
    return (
      <Page>
        <BackLink href="/app/activity" label="Back to activity" />
        <ErrorBox
          message={
            is404
              ? "Event not found. It may have been deleted, or you may not have access to it."
              : `Failed to load event: ${error.message}`
          }
        />
      </Page>
    );
  }

  if (!event) return null;

  const ts = new Date(event.timestamp);

  return (
    <Page>
      <BackLink href="/app/activity" label="Back to activity" />

      <div className="flex items-center gap-3 flex-wrap mb-5">
        <h1 className="text-[26px] font-bold tracking-tight capitalize">
          {event.event_type.replace(/_/g, " ")}
        </h1>
        <Pill tone={severityTone[event.severity]}>{event.severity.toUpperCase()}</Pill>
        <span className="text-[12.5px] text-[var(--tk-22)] font-mono">
          {ts.toLocaleString("en-IN")}
        </span>
        <span className="text-[12.5px] text-[var(--tk-22)]">
          {(event.confidence * 100).toFixed(0)}% confidence
        </span>
      </div>

      {/* Renders nothing unless this event correlates with activity on a
          connected camera. Journeys are adjacency + timing, never re-ID. */}
      <div className="mb-4">
        <JourneyCard eventId={event.id} mapHref={`/app/map?event=${event.id}`} />
        <AppearanceMatchesCard eventId={event.id} />
      </div>

      <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
        <Card className="md:col-span-2 space-y-3">
          {event.snapshot_url ? (
            // eslint-disable-next-line @next/next/no-img-element
            <img
              src={event.snapshot_url}
              alt={event.event_type}
              className="w-full rounded-[10px] border border-[var(--tk-23)]"
            />
          ) : (
            <div className="w-full aspect-video rounded-[10px] border border-[var(--tk-23)] bg-[var(--tk-24)] flex items-center justify-center text-[13px] text-[var(--tk-22)]">
              No snapshot available
            </div>
          )}

          {event.clip_url && (
            <div className="space-y-3">
              <Btn onClick={() => setShowClip((v) => !v)} className="inline-flex items-center gap-2">
                {showClip ? <ChevronDown size={14} /> : <Play size={14} />}
                {showClip ? "Hide clip" : "Play clip"}
              </Btn>
              {showClip && (
                <video
                  controls
                  preload="metadata"
                  src={event.clip_url}
                  className="w-full rounded-[10px] border border-[var(--tk-23)] bg-black"
                />
              )}
            </div>
          )}
        </Card>

        <Card className="space-y-4">
          <Section label="Description">
            <p className="text-[13px] text-[var(--tk-25)] leading-relaxed">
              {event.description}
            </p>
          </Section>

          <Section label="Status">
            <div className="flex flex-wrap gap-1.5">
              {STATUSES.map((s) => {
                const active = (event.status ?? "new") === s;
                return (
                  <button
                    key={s}
                    onClick={() => !active && statusMutation.mutate(s)}
                    disabled={statusMutation.isPending || !canFeedback}
                    className={`text-[11px] px-2.5 py-1 rounded-full capitalize transition-colors disabled:opacity-50 ${
                      active
                        ? "bg-[var(--tk-gold-fill)] text-[var(--tk-27)] font-semibold"
                        : "bg-[var(--tk-24)] text-[var(--tk-28)] hover:bg-[var(--tk-29)]"
                    }`}
                  >
                    {s}
                  </button>
                );
              })}
            </div>
            {statusMutation.isError && (
              <p className="text-[11.5px] text-[var(--tk-30)] mt-2">
                {(statusMutation.error as Error).message}
              </p>
            )}
          </Section>

          {canFeedback && sirens.length > 0 && (
            <Section label="Respond">
              <div className="flex flex-wrap gap-1.5">
                {sirens.map((name) => (
                  <Btn
                    key={name}
                    variant="danger"
                    onClick={() => sirenMutation.mutate(name)}
                    disabled={sirenMutation.isPending}
                  >
                    Sound siren: {name}
                  </Btn>
                ))}
              </div>
              {sirenMutation.isSuccess && (
                <p className="text-[11.5px] text-[var(--tk-28)] mt-2">
                  Sent to the edge box.
                </p>
              )}
              {sirenMutation.isError && (
                <p className="text-[11.5px] text-[var(--tk-30)] mt-2">
                  {(sirenMutation.error as Error).message}
                </p>
              )}
            </Section>
          )}

          <Section label="Camera">
            <p className="text-[11.5px] font-mono text-[var(--tk-28)] break-all">
              {event.camera_id}
            </p>
          </Section>

          <Section label="AI model">
            <p className="text-[13px] text-[var(--tk-25)]">{event.ai_model || "—"}</p>
            <p className="text-[11.5px] text-[var(--tk-22)] mt-1">
              Raw confidence: {event.confidence.toFixed(4)}
            </p>
            {event.verification && (
              <p className="text-[11.5px] text-[var(--tk-28)] mt-1">
                Gemini check before call/siren: {event.verification}
                {event.verification_reason ? ` (${event.verification_reason})` : ""}
              </p>
            )}
          </Section>

          <Section label="Detection feedback">
            {event.feedback ? (
              <div className="space-y-1">
                <Pill tone="neutral">Marked as {event.feedback}</Pill>
                {event.feedback_label && (
                  <p className="text-[11.5px] text-[var(--tk-22)]">
                    Label: {event.feedback_label}
                  </p>
                )}
                {event.feedback_at && (
                  <p className="text-[11.5px] text-[var(--tk-22)]">
                    {new Date(event.feedback_at).toLocaleString("en-IN")}
                  </p>
                )}
              </div>
            ) : canFeedback ? (
              <div className="space-y-2">
                <div className="flex flex-wrap gap-2">
                  <Btn
                    onClick={() => feedbackMutation.mutate({ feedback: "approved" })}
                    disabled={feedbackMutation.isPending}
                  >
                    Approve
                  </Btn>
                  <Btn
                    variant="danger"
                    onClick={() => feedbackMutation.mutate({ feedback: "rejected" })}
                    disabled={feedbackMutation.isPending}
                  >
                    Reject
                  </Btn>
                  <Btn
                    onClick={() => setReclassifyOpen((v) => !v)}
                    disabled={feedbackMutation.isPending}
                  >
                    Reclassify
                  </Btn>
                </div>
                {reclassifyOpen && (
                  <div className="flex gap-2">
                    <input
                      type="text"
                      value={reclassifyLabel}
                      onChange={(e) => setReclassifyLabel(e.target.value)}
                      placeholder="New label"
                      className={inputClass}
                    />
                    <Btn
                      variant="primary"
                      onClick={() =>
                        reclassifyLabel.trim() &&
                        feedbackMutation.mutate({
                          feedback: "reclassified",
                          label: reclassifyLabel.trim(),
                        })
                      }
                      disabled={!reclassifyLabel.trim() || feedbackMutation.isPending}
                    >
                      Save
                    </Btn>
                  </div>
                )}
                {feedbackMutation.isError && (
                  <p className="text-[11.5px] text-[var(--tk-30)]">
                    {(feedbackMutation.error as Error).message}
                  </p>
                )}
              </div>
            ) : (
              <p className="text-[11.5px] text-[var(--tk-22)]">No feedback yet</p>
            )}
          </Section>
        </Card>
      </div>
    </Page>
  );
}

function Section({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div>
      <p className="text-[11px] uppercase tracking-[0.04em] text-[var(--tk-22)] mb-1.5">
        {label}
      </p>
      {children}
    </div>
  );
}
