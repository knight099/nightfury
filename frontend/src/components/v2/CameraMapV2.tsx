"use client";

import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { Camera as CameraIcon, X } from "lucide-react";
import { api } from "@/lib/api";
import { StatusDot } from "@/components/shared/status-dot";
import { Skeleton } from "@/components/ui/Skeleton";
import { Page, PageHeader, EmptyState, inputClass } from "@/components/v2/ui";
import { MAP_INTRO_COPY, MAP_PRIVACY_CAVEAT } from "@/components/map/CameraMap";
import type { CameraConnection } from "@/types";

/**
 * Camera map (V2) — a spatial node/edge canvas, matching the original
 * mockup's mapNodes/mapLines design (docs/superpowers/specs/2026-08-13-
 * camera-map-journeys-design.md) rather than the grid-of-buttons-plus-a-list
 * the first V2 port shipped with. Data and mutation logic are unchanged from
 * components/map/CameraMap.tsx; copy is imported from there so the privacy
 * claim can't drift between the two shells.
 *
 * Cameras have no real coordinates, so position is a deterministic grid
 * layout over the panel rather than anything geographic — good enough to
 * turn "which cameras are linked" into something you see, not something you
 * read out of a list.
 */
export default function CameraMapV2({ eventId = null }: { eventId?: string | null } = {}) {
  const qc = useQueryClient();
  const [siteId, setSiteId] = useState<string | null>(null);
  const [selected, setSelected] = useState<string | null>(null);

  const { data: sites, isLoading: sitesLoading } = useQuery({
    queryKey: ["sites"],
    queryFn: () => api.getSites(),
  });
  const { data: seedEvent } = useQuery({
    queryKey: ["event", eventId],
    queryFn: () => api.getEvent(eventId as string),
    enabled: !!eventId,
  });
  const { data: journey } = useQuery({
    queryKey: ["journey", eventId],
    queryFn: () => api.getEventJourney(eventId as string),
    enabled: !!eventId,
  });
  const activeSiteId = siteId ?? seedEvent?.site_id ?? sites?.[0]?.id ?? null;
  const showJourney = !!journey && !!seedEvent && activeSiteId === seedEvent.site_id;
  const trail = showJourney ? journey.steps : [];

  const { data: cameras, isLoading: camsLoading } = useQuery({
    queryKey: ["cameras", activeSiteId],
    queryFn: () => api.getCameras({ site_id: activeSiteId as string }),
    enabled: !!activeSiteId,
  });

  const { data: connections, isLoading: connLoading } = useQuery({
    queryKey: ["camera-connections", activeSiteId],
    queryFn: () => api.getCameraConnections(activeSiteId as string),
    enabled: !!activeSiteId,
  });

  const invalidate = () =>
    qc.invalidateQueries({ queryKey: ["camera-connections", activeSiteId] });

  const create = useMutation({
    mutationFn: (v: { a: string; b: string }) =>
      api.createCameraConnection(activeSiteId as string, {
        camera_a_id: v.a,
        camera_b_id: v.b,
      }),
    onSuccess: invalidate,
  });

  const remove = useMutation({
    mutationFn: (id: string) => api.deleteCameraConnection(activeSiteId as string, id),
    onSuccess: invalidate,
  });

  const relabel = useMutation({
    mutationFn: (v: { id: string; label: string }) =>
      api.updateCameraConnection(activeSiteId as string, v.id, v.label || null),
    onSuccess: invalidate,
  });

  const byId = useMemo(
    () => Object.fromEntries((cameras ?? []).map((c) => [c.id, c])),
    [cameras]
  );

  // Deterministic grid layout in percentage space — stable across
  // re-renders as long as the camera list doesn't reorder.
  const positions = useMemo(() => {
    const ids = (cameras ?? []).map((c) => c.id);
    const n = ids.length;
    const cols = Math.max(1, Math.ceil(Math.sqrt(n)));
    const rows = Math.max(1, Math.ceil(n / cols));
    const pos: Record<string, [number, number]> = {};
    ids.forEach((id, i) => {
      const col = i % cols;
      const row = Math.floor(i / cols);
      const x = cols === 1 ? 50 : 15 + col * (70 / (cols - 1));
      const y = rows === 1 ? 50 : 20 + row * (60 / (rows - 1));
      pos[id] = [x, y];
    });
    return pos;
  }, [cameras]);

  const linkedToSelected = useMemo(() => {
    if (!selected) return new Set<string>();
    const s = new Set<string>();
    for (const c of connections ?? []) {
      if (c.camera_a_id === selected) s.add(c.camera_b_id);
      if (c.camera_b_id === selected) s.add(c.camera_a_id);
    }
    return s;
  }, [connections, selected]);

  function handleClick(cameraId: string) {
    if (!selected) {
      setSelected(cameraId);
      return;
    }
    if (selected === cameraId) {
      setSelected(null);
      return;
    }
    const existing = (connections ?? []).find(
      (c) =>
        (c.camera_a_id === selected && c.camera_b_id === cameraId) ||
        (c.camera_b_id === selected && c.camera_a_id === cameraId)
    );
    if (existing) {
      remove.mutate(existing.id);
    } else {
      create.mutate({ a: selected, b: cameraId });
    }
    setSelected(null);
  }

  if (sitesLoading) {
    return (
      <Page wide>
        <Skeleton className="h-64 w-full" />
      </Page>
    );
  }

  if (!sites?.length) {
    return (
      <Page wide>
        <PageHeader title="Camera map" />
        <EmptyState title="No sites yet" hint="Add a site to start mapping cameras." />
      </Page>
    );
  }

  const hint = selected
    ? `Click another camera to link with ${byId[selected]?.name ?? "it"}`
    : "Click two cameras to connect them";

  return (
    <Page wide>
      <PageHeader
        title="Camera map"
        subtitle={MAP_INTRO_COPY}
        action={
          <select
            value={activeSiteId ?? ""}
            onChange={(e) => {
              setSiteId(e.target.value);
              setSelected(null);
            }}
            className={`${inputClass} !w-auto shrink-0`}
          >
            {sites.map((s) => (
              <option key={s.id} value={s.id}>
                {s.name}
              </option>
            ))}
          </select>
        }
      />

      <p className="-mt-4 mb-6 max-w-2xl text-[12px] leading-relaxed text-[var(--tk-22)]">
        {MAP_PRIVACY_CAVEAT}
      </p>

      {camsLoading || connLoading ? (
        <Skeleton className="h-[520px] w-full" />
      ) : (cameras ?? []).length === 0 ? (
        <EmptyState
          title="No cameras at this site yet"
          hint="Add a camera before drawing connections."
        />
      ) : (
        <div
          className="relative h-[520px] overflow-hidden rounded-[20px] border border-[var(--tk-23)]"
          style={{
            backgroundColor: "var(--tk-57)",
            backgroundImage: "radial-gradient(oklch(22% 0.015 265) 1px, transparent 1px)",
            backgroundSize: "22px 22px",
          }}
        >
          <div className="absolute left-4 top-4 flex items-center gap-2 rounded-full border border-[var(--tk-61)] bg-[var(--tk-24)]/90 px-3 py-1.5 text-[11.5px] font-semibold text-[var(--tk-85)]">
            {hint}
            {selected && (
              <button
                onClick={() => setSelected(null)}
                className="ml-1 text-[var(--tk-26)] hover:underline"
              >
                Cancel
              </button>
            )}
          </div>
          <div className="absolute right-4 top-4 rounded-full bg-[var(--tk-90)] px-2.5 py-1.5 text-[11px] font-semibold text-[var(--tk-91)]">
            {(connections ?? []).length} connected
          </div>

          <svg
            width="100%"
            height="100%"
            viewBox="0 0 100 100"
            preserveAspectRatio="none"
            className="absolute inset-0"
          >
            {(connections ?? []).map((conn: CameraConnection) => {
              const a = positions[conn.camera_a_id];
              const b = positions[conn.camera_b_id];
              if (!a || !b) return null;
              return (
                <line
                  key={conn.id}
                  x1={a[0]}
                  y1={a[1]}
                  x2={b[0]}
                  y2={b[1]}
                  stroke="oklch(38% 0.02 265)"
                  strokeWidth={0.6}
                  strokeDasharray="2,2"
                />
              );
            })}
            {trail.slice(1).map((step, i) => {
              const a = positions[trail[i].camera_id];
              const b = positions[step.camera_id];
              if (!a || !b) return null;
              return (
                <line
                  key={`trail-${step.event_id}`}
                  x1={a[0]}
                  y1={a[1]}
                  x2={b[0]}
                  y2={b[1]}
                  stroke="#ffca64"
                  strokeLinecap="round"
                  strokeWidth={3}
                  vectorEffect="non-scaling-stroke"
                />
              );
            })}
          </svg>

          {(connections ?? []).map((conn: CameraConnection) => {
            const a = positions[conn.camera_a_id];
            const b = positions[conn.camera_b_id];
            if (!a || !b) return null;
            const midX = (a[0] + b[0]) / 2;
            const midY = (a[1] + b[1]) / 2;
            return (
              <div
                key={conn.id}
                className="absolute flex -translate-x-1/2 -translate-y-1/2 items-center gap-1 rounded-full border border-[var(--tk-66)] bg-[var(--tk-24)] py-0.5 pl-2.5 pr-0.5"
                style={{ left: `${midX}%`, top: `${midY}%` }}
              >
                <input
                  defaultValue={conn.label ?? ""}
                  placeholder="Label"
                  onBlur={(e) => {
                    if (e.target.value !== (conn.label ?? "")) {
                      relabel.mutate({ id: conn.id, label: e.target.value });
                    }
                  }}
                  className="w-24 bg-transparent text-[11px] text-[var(--tk-69)] outline-none placeholder:text-[var(--tk-82)]"
                />
                <button
                  onClick={() => remove.mutate(conn.id)}
                  title="Remove this connection"
                  className="flex h-[18px] w-[18px] shrink-0 items-center justify-center rounded-full text-[var(--tk-22)] hover:bg-[var(--tk-92)] hover:text-[var(--tk-25)]"
                >
                  <X size={11} />
                </button>
              </div>
            );
          })}

          {(cameras ?? []).map((camera) => {
            const [x, y] = positions[camera.id] ?? [50, 50];
            const isSelected = selected === camera.id;
            const isLinked = linkedToSelected.has(camera.id);
            const stops = trail
              .map((t, i) => ({ n: i + 1, t }))
              .filter(({ t }) => t.camera_id === camera.id);
            return (
              <button
                key={camera.id}
                onClick={() => handleClick(camera.id)}
                title={camera.name}
                className={`absolute flex w-[104px] -translate-x-1/2 -translate-y-1/2 flex-col items-center gap-2 rounded-[14px] border p-2.5 transition-colors ${
                  isSelected
                    ? "border-[var(--tk-93)] bg-[var(--tk-90)] text-[var(--tk-94)] shadow-[0_0_0_4px_oklch(60%_0.14_84/0.18)]"
                    : "border-[var(--tk-61)] bg-[var(--tk-65)] text-[var(--tk-69)] hover:border-[var(--tk-95)]"
                }`}
                style={{ left: `${x}%`, top: `${y}%` }}
              >
                <span
                  className={`relative flex h-[30px] w-[30px] shrink-0 items-center justify-center rounded-[9px] ${
                    isSelected
                      ? "bg-[var(--tk-96)] text-[var(--tk-97)]"
                      : "bg-[var(--tk-78)] text-[var(--tk-70)]"
                  }`}
                >
                  <CameraIcon size={15} />
                  <span className="absolute -right-0.5 -top-0.5">
                    <StatusDot status={camera.status} />
                  </span>
                </span>
                <span className="line-clamp-2 text-center text-[12px] font-bold leading-tight break-words">
                  {camera.name}
                </span>
                {stops.length > 0 && (
                  <span className="absolute -left-2 -top-2 flex gap-0.5">
                    {stops.map(({ n, t }) => (
                      <span
                        key={t.event_id}
                        title={new Date(t.timestamp).toLocaleTimeString()}
                        className={`flex h-[20px] min-w-[20px] items-center justify-center rounded-full px-1 text-[11px] font-bold ${
                          t.is_seed
                            ? "bg-[var(--tk-98)] text-[var(--tk-99)]"
                            : "bg-[var(--tk-75)] text-[var(--tk-99)]"
                        }`}
                      >
                        {n}
                      </span>
                    ))}
                  </span>
                )}
                {selected && isLinked && (
                  <span className="text-center text-[10px] font-normal leading-tight text-[var(--tk-40)]">
                    linked — click to unlink
                  </span>
                )}
              </button>
            );
          })}

          {(connections ?? []).length === 0 && (
            <div className="pointer-events-none absolute inset-x-0 bottom-24 text-center text-[12.5px] text-[var(--tk-82)]">
              No connections yet — click two cameras to link them.
            </div>
          )}
        </div>
      )}
      {showJourney && journey.has_journey && (
        <div className="mt-4 rounded-[14px] border border-[var(--tk-100)] bg-[var(--tk-101)]/95 p-3">
          <div className="flex items-center justify-between gap-3">
            <span className="text-[12.5px] font-semibold text-[var(--tk-75)]">Journey</span>
            <Link href="/app/map" className="text-[11.5px] text-[var(--tk-47)] hover:underline">
              Clear
            </Link>
          </div>
          <ol className="mt-1.5 flex flex-wrap items-center gap-x-2 gap-y-1 text-[12px] text-[var(--tk-102)]">
            {trail.map((t, i) => (
              <li key={t.event_id} className="flex items-center gap-2">
                {i > 0 && <span className="text-[var(--tk-47)]">→</span>}
                <Link href={`/app/activity/${t.event_id}`} className="hover:underline">
                  <span className={t.is_seed ? "text-[var(--tk-98)]" : "text-[var(--tk-75)]"}>{i + 1}</span>{" "}
                  {t.camera_name}{" "}
                  <span className="font-mono text-[11px] text-[var(--tk-47)]">
                    {new Date(t.timestamp).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}
                  </span>
                  {t.appearance_score != null && (
                    <span className="text-[11px] text-[var(--tk-47)]"> · {Math.round(t.appearance_score * 100)}%</span>
                  )}
                </Link>
              </li>
            ))}
          </ol>
          <p className="mt-1.5 text-[11px] leading-snug text-[var(--tk-47)]">{journey.summary}</p>
        </div>
      )}
      {showJourney && !journey.has_journey && (
        <div className="mt-4 rounded-[14px] border border-[var(--tk-100)] bg-[var(--tk-101)]/95 p-3 text-[12px] text-[var(--tk-47)]">
          Nothing on a connected camera around this event.
        </div>
      )}

    </Page>
  );
}
