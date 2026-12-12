"use client";

import Link from "next/link";
import { useQuery } from "@tanstack/react-query";
import { ArrowRight, BookOpen, PanelsTopLeft, Sparkles } from "lucide-react";
import { useAuthStore } from "@/lib/store";
import { api } from "@/lib/api";
import { HomeCameraTile, unassigned } from "@/components/v2/HomeCameraTile";
import { ActivityRow } from "@/components/v2/ActivityRow";

export default function Overview() {
  const role = useAuthStore((s) => s.user?.role);
  const canManage = role && ["admin", "owner", "super_admin"].includes(role);
  const cameras = useQuery({
    queryKey: ["cameras"],
    queryFn: () => api.getCameras(),
    refetchInterval: 30000,
  });
  const open = useQuery({
    queryKey: ["events", "overview", "open"],
    queryFn: () => api.getEvents({ status: "open", per_page: 6 }),
    refetchInterval: 15000,
  });
  const list = cameras.data ?? [];
  const online = list.filter((c) => c.status === "online" && !unassigned(c)).length;
  const missing = list.filter(unassigned).length;
  const offline = list.length - online - missing;
  const ratio = list.length ? online / list.length : 0;
  const known = !!cameras.data && !cameras.isError;
  const empty = known && !list.length;
  return (
    <div className="nw-page">
      <header className="nw-head">
        <div>
          <div className="nw-kicker">Workspace</div>
          <h1>Overview</h1>
        </div>
        <div className="flex flex-wrap gap-2">
          <Link className="nw-btn" href="/app/guide">
            <BookOpen size={16} />
            Setup guide
          </Link>
          <Link
            className="nw-btn primary"
            href={empty && canManage ? "/app/cameras/connect" : "/app/wall"}
          >
            <PanelsTopLeft size={16} />
            {empty && canManage ? "Connect camera" : "Live view"}
          </Link>
        </div>
      </header>
      <section className="nw-hero">
        <div className="nw-dial" aria-hidden>
          <svg viewBox="0 0 160 160" fill="none">
            <circle
              cx="80"
              cy="80"
              r="76"
              stroke="#8191a3"
              strokeWidth="5"
              strokeDasharray="1 4"
              opacity=".5"
            />
            <circle cx="80" cy="80" r="65" stroke="#273846" strokeWidth="8" />
            <circle
              cx="80"
              cy="80"
              r="65"
              stroke="#64e6c2"
              strokeWidth="8"
              strokeLinecap={ratio ? "round" : "butt"}
              pathLength="100"
              strokeDasharray={`${100 * ratio} 100`}
              transform="rotate(-90 80 80)"
            />
          </svg>
          <div>
            <strong>{known ? online : "–"}</strong>
            <span> / {known ? list.length : "–"}</span>
            <small>Online</small>
          </div>
        </div>
        <div className="flex-1">
          <div className="nw-kicker">Camera coverage</div>
          <h2>
            {!known
              ? cameras.isError
                ? "Status unavailable"
                : "Checking cameras…"
              : empty
                ? canManage
                  ? "Connect your first camera"
                  : "No cameras assigned"
                : offline + missing
                  ? `${offline + missing} camera${offline + missing === 1 ? "" : "s"} need${offline + missing === 1 ? "s" : ""} attention`
                  : "All cameras online"}
          </h2>
          <p>
            {empty
              ? "Start with a location, then pair your edge box."
              : "Online count includes cameras assigned to an edge box."}
          </p>
          <div className="nw-segments" aria-hidden>
            {list.slice(0, 64).map((c) => (
              <i
                key={c.id}
                style={{
                  background: unassigned(c) ? "#ffc65a" : c.status === "online" ? "#64e6c2" : "#ff8088",
                }}
              />
            ))}
          </div>
          {cameras.isError ? (
            <button className="nw-btn" onClick={() => cameras.refetch()}>
              Retry
            </button>
          ) : (
            <Link className="nw-text" href={empty ? "/app/guide" : "/app/cameras"}>
              {empty
                ? "Start setup"
                : known
                  ? [missing && `${missing} unassigned`, offline && `${offline} offline or error`]
                      .filter(Boolean)
                      .join(" · ") || "View cameras"
                  : "View cameras"}{" "}
              <ArrowRight size={15} />
            </Link>
          )}
        </div>
        <Link className="nw-assist" href="/app/assistant">
          <Sparkles size={22} />
          <strong>Ask Nightwatch</strong>
          <span>Explore events or create a rule</span>
          <ArrowRight size={16} />
        </Link>
      </section>
      <div className="grid xl:grid-cols-[1.35fr_1fr] gap-7">
        <section className="min-w-0">
          <div className="nw-sub">
            <h2>Camera snapshots</h2>
            <Link href="/app/cameras">View all →</Link>
          </div>
          <div className="grid sm:grid-cols-2 gap-4">
            {list.slice(0, 4).map((c) => (
              <HomeCameraTile key={c.id} camera={c} />
            ))}
          </div>
          {!list.length && (
            <div className="nw-panel p-8 text-sm">
              {empty
                ? "Snapshots will appear after your first camera sends a frame."
                : cameras.isError
                  ? "Cameras unavailable."
                  : "Loading snapshots…"}
            </div>
          )}
        </section>
        <section className="min-w-0">
          <div className="nw-sub">
            <h2>Open events {open.data && <span>{open.data.total}</span>}</h2>
            <Link href="/app/activity">Activity →</Link>
          </div>
          <div className="nw-panel overflow-hidden">
            {open.isError ? (
              <button className="nw-btn m-4" onClick={() => open.refetch()}>
                Retry events
              </button>
            ) : open.data?.events.length ? (
              open.data.events.map((e) => (
                <ActivityRow
                  key={e.id}
                  event={e}
                  cameraName={list.find((c) => c.id === e.camera_id)?.name ?? "Unknown camera"}
                />
              ))
            ) : (
              <div className="p-8 text-sm text-slate-400">
                {open.isLoading ? "Loading events…" : "No open events."}
              </div>
            )}
          </div>
        </section>
      </div>
    </div>
  );
}
