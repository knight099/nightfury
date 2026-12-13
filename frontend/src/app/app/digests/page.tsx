"use client";

import Link from "next/link";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "@/lib/api";
import { Skeleton } from "@/components/ui/Skeleton";

export default function DigestsPageV2() {
  const queryClient = useQueryClient();

  const { data: digestsData, isLoading, isError, error } = useQuery({
    queryKey: ["digests"],
    queryFn: () => api.getDigests(),
  });

  const {
    data: prefs,
    isError: prefsError,
    error: prefsErrorObj,
  } = useQuery({
    queryKey: ["digest-preferences"],
    queryFn: () => api.getDigestPreferences(),
  });

  const updatePrefs = useMutation({
    mutationFn: (body: Parameters<typeof api.updateDigestPreferences>[0]) =>
      api.updateDigestPreferences(body),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["digest-preferences"] }),
  });

  return (
    <div className="max-w-[1040px] mx-auto px-12 pt-12 pb-20">
      <div className="text-[28px] font-bold tracking-tight mb-6">Digests</div>

      {prefsError ? (
        <div className="mb-8 text-sm text-[var(--tk-30)]">
          {prefsErrorObj instanceof Error
            ? prefsErrorObj.message
            : "Couldn't load your digest schedule."}
        </div>
      ) : prefs ? (
        <div className="mb-8 text-sm">
          <div className="flex gap-6">
            <label className="flex items-center gap-2">
              <input
                type="checkbox"
                checked={prefs.morning_enabled}
                disabled={updatePrefs.isPending}
                onChange={(e) => updatePrefs.mutate({ ...prefs, morning_enabled: e.target.checked })}
              />
              Morning digest ({prefs.morning_local_time})
            </label>
            <label className="flex items-center gap-2">
              <input
                type="checkbox"
                checked={prefs.evening_enabled}
                disabled={updatePrefs.isPending}
                onChange={(e) => updatePrefs.mutate({ ...prefs, evening_enabled: e.target.checked })}
              />
              Evening digest ({prefs.evening_local_time})
            </label>
          </div>
          {updatePrefs.isError && (
            <div className="mt-2 text-[13px] text-[var(--tk-30)]">
              {updatePrefs.error instanceof Error
                ? `Couldn't save that change: ${updatePrefs.error.message}`
                : "Couldn't save that change."}
            </div>
          )}
        </div>
      ) : null}

      {isLoading ? (
        <Skeleton className="h-96 w-full" />
      ) : isError ? (
        <div className="p-6 text-sm text-center text-[var(--tk-30)] border border-[var(--tk-30)] rounded-[14px] bg-[var(--tk-31)]">
          Failed to load digests: {error?.message || "Unknown error"}
        </div>
      ) : (
        <div className="flex flex-col gap-3">
          {(digestsData?.items ?? []).length > 0 ? (
            digestsData!.items.map((d) => (
              <Link
                key={d.id}
                href={`/app/digests/${d.id}`}
                className="block bg-[var(--tk-36)] border border-[var(--tk-23)] rounded-[14px] px-5 py-4"
              >
                <div className="text-sm font-semibold mb-1">{d.payload.headline}</div>
                <div className="text-xs text-[var(--tk-37)]">
                  {new Date(d.range_start).toLocaleDateString()} · {d.event_count} events
                </div>
              </Link>
            ))
          ) : (
            <div className="text-sm text-[var(--tk-22)]">No digests yet.</div>
          )}
        </div>
      )}
    </div>
  );
}
