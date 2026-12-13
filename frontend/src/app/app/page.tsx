"use client";

import Link from "next/link";
import { useQuery } from "@tanstack/react-query";
import { ArrowRight, PanelsTopLeft, Plus } from "lucide-react";
import { useAuthStore } from "@/lib/store";
import { api } from "@/lib/api";
import { HomeCameraTile, unassigned } from "@/components/v2/HomeCameraTile";
import { ActivityRow } from "@/components/v2/ActivityRow";
import type { Camera } from "@/types";

function greeting(now: Date) {
  const h = now.getHours();
  if (h < 5) return "Night shift";
  if (h < 12) return "Good morning";
  if (h < 17) return "Good afternoon";
  return "Good evening";
}

function problem(c: Camera) {
  if (unassigned(c)) return "no edge box is analysing it";
  if (c.status === "error") return "reporting an error";
  return "offline";
}

export default function Overview() {
  const user = useAuthStore((s) => s.user);
  const canManage = !!user && ["admin", "owner", "super_admin"].includes(user.role);
  const cameras = useQuery({
    queryKey: ["cameras"],
    queryFn: () => api.getCameras(),
    refetchInterval: 30000,
  });
  const open = useQuery({
    queryKey: ["events", "overview", "open"],
    queryFn: () => api.getEvents({ status: "open", per_page: 8 }),
    refetchInterval: 15000,
  });

  const list = cameras.data ?? [];
  const known = !!cameras.data && !cameras.isError;
  const empty = known && !list.length;
  const healthy = list.filter((c) => c.status === "online" && !unassigned(c));
  const trouble = list.filter((c) => !(c.status === "online" && !unassigned(c)));
  const now = new Date();
  const firstName = user?.name?.split(" ")[0];
  const openCount = open.data?.total ?? 0;

  return (
    <div className="nw-page">
      <header className="nw-head">
        <div>
          <p className="text-[13px] text-[var(--tk-71)] mb-1">
            {now.toLocaleDateString(undefined, { weekday: "long", day: "numeric", month: "long" })}
          </p>
          <h1>
            {greeting(now)}
            {firstName ? `, ${firstName}` : ""}
          </h1>
        </div>
        <div className="flex flex-wrap gap-2">
          {canManage && (
            <Link className="nw-btn" href="/app/cameras/connect">
              <Plus size={16} />
              Add cameras
            </Link>
          )}
          <Link className="nw-btn primary" href="/app/wall">
            <PanelsTopLeft size={16} />
            Live view
          </Link>
        </div>
      </header>

      <section className="nw-panel px-6 py-5 mb-9" aria-live="polite">
        {!known ? (
          <div className="flex flex-wrap items-center gap-3 text-[15px]">
            {cameras.isError ? (
              <>
                <span>Couldn&apos;t load your cameras.</span>
                <button className="nw-btn" onClick={() => cameras.refetch()}>
                  Try again
                </button>
              </>
            ) : (
              <span className="text-[var(--tk-47)]">Checking cameras…</span>
            )}
          </div>
        ) : empty ? (
          <div className="flex flex-wrap items-center justify-between gap-4">
            <p className="!text-[15px] !mt-0 !text-[var(--tk-72)]">
              {canManage
                ? "No cameras yet. Plug in your edge box and pair it to get started."
                : "No cameras are shared with you yet. Ask an owner or admin to add you to a site."}
            </p>
            {canManage && (
              <Link className="nw-btn primary" href="/app/guide">
                Start setup <ArrowRight size={15} />
              </Link>
            )}
          </div>
        ) : (
          <div className="grid gap-5 lg:grid-cols-[minmax(0,1fr)_minmax(0,1.2fr)] lg:items-start">
            <div>
              <p className="!mt-0 !text-[18px] !leading-snug !text-[var(--tk-72)] font-semibold">
                {trouble.length === 0
                  ? `All ${list.length} cameras are being watched.`
                  : `${healthy.length} of ${list.length} cameras are being watched.`}
              </p>
              <p className="!mt-1 !text-[14px]">
                {openCount === 0
                  ? "Nothing waiting for anyone."
                  : `${openCount} event${openCount === 1 ? "" : "s"} still open.`}
              </p>
              <div className="mt-4 flex h-1.5 max-w-md gap-[3px] overflow-hidden rounded-full" aria-hidden>
                {list.slice(0, 80).map((c) => (
                  <span
                    key={c.id}
                    className="flex-1"
                    style={{ background: c.status === "online" && !unassigned(c) ? "#64e6c2" : unassigned(c) ? "#ffca64" : "#ff8088" }}
                  />
                ))}
              </div>
            </div>
            {trouble.length > 0 && (
              <ul className="text-[14px] divide-y divide-[var(--tk-73)] border-t border-[var(--tk-73)] lg:border-t-0">
                {trouble.slice(0, 4).map((c) => (
                  <li key={c.id}>
                    <Link href={`/app/cameras/${c.id}`} className="flex items-center justify-between gap-3 py-2.5 hover:text-[var(--tk-ink)] group">
                      <span className="min-w-0 truncate">
                        <span className="font-semibold">{c.name}</span>
                        <span className="text-[var(--tk-47)]"> is {problem(c)}</span>
                      </span>
                      <ArrowRight size={15} className="shrink-0 text-[var(--tk-74)] group-hover:text-[var(--tk-ink)]" />
                    </Link>
                  </li>
                ))}
                {trouble.length > 4 && (
                  <li className="py-2.5">
                    <Link href="/app/cameras" className="text-[var(--tk-75)]">
                      {trouble.length - 4} more →
                    </Link>
                  </li>
                )}
              </ul>
            )}
          </div>
        )}
      </section>

      <div className="grid xl:grid-cols-[1.25fr_1fr] gap-8">
        <section className="min-w-0">
          <div className="nw-sub !mb-4">
            <h2>Waiting for someone</h2>
            <Link href="/app/activity">All activity →</Link>
          </div>
          <div className="nw-panel overflow-hidden">
            {open.isError ? (
              <div className="p-6 text-sm text-[var(--tk-47)]">
                Couldn&apos;t load events.{" "}
                <button className="underline underline-offset-4" onClick={() => open.refetch()}>
                  Try again
                </button>
              </div>
            ) : open.data?.events.length ? (
              open.data.events.map((e) => (
                <ActivityRow
                  key={e.id}
                  event={e}
                  cameraName={list.find((c) => c.id === e.camera_id)?.name ?? "Unknown camera"}
                />
              ))
            ) : (
              <div className="p-6 text-sm text-[var(--tk-47)]">
                {open.isLoading ? "Loading…" : "Nothing open. New events will show up here as they happen."}
              </div>
            )}
          </div>
        </section>

        <section className="min-w-0">
          <div className="nw-sub !mb-4">
            <h2>Cameras</h2>
            {list.length > 0 && <Link href="/app/cameras">All {list.length} →</Link>}
          </div>
          {list.length ? (
            <div className="grid grid-cols-2 gap-3">
              {[...trouble, ...healthy].slice(0, 4).map((c) => (
                <HomeCameraTile key={c.id} camera={c} />
              ))}
            </div>
          ) : (
            <div className="nw-panel p-6 text-sm text-[var(--tk-47)]">
              {empty ? "Pictures from your cameras will show here." : cameras.isError ? "Cameras unavailable." : "Loading…"}
            </div>
          )}
        </section>
      </div>
    </div>
  );
}
