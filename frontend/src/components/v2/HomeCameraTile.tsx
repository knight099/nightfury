"use client";

import Link from "next/link";
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { ArrowUpRight } from "lucide-react";
import { when } from "@/lib/when";
import { api } from "@/lib/api";
import type { Camera } from "@/types";

export function unassigned(camera: Camera) {
  return camera.analysed === false || camera.agent_id === null;
}

export function HomeCameraTile({ camera }: { camera: Camera }) {
  const [broken, setBroken] = useState("");
  const missing = unassigned(camera);
  const online = camera.status === "online";
  const { data: frame, isLoading } = useQuery({
    queryKey: ["camera-latest-frame", camera.id],
    queryFn: () => api.getCameraLatestFrame(camera.id),
    refetchInterval: online && !missing ? 30000 : false,
    staleTime: 25000,
    retry: false,
  });
  const preview = frame?.url && frame.url !== broken;
  return (
    <Link href={`/app/cameras/${camera.id}`} className="nw-tile">
      <div className="nw-preview">
        {preview && frame ? (
          // eslint-disable-next-line @next/next/no-img-element
          <img loading="lazy" alt="" src={frame.url} onError={() => setBroken(frame.url)} />
        ) : (
          <div className="text-xs text-slate-500">
            {isLoading ? "Loading picture…" : online ? "No picture yet" : "No picture"}
          </div>
        )}
        <span className="nw-state" data-tone={missing ? "amber" : online ? "green" : "red"}>
          {missing ? "Unassigned" : camera.status}
        </span>
      </div>
      <div className="flex items-center justify-between gap-2 p-4">
        <div className="min-w-0">
          <div className="truncate font-semibold text-sm">{camera.name}</div>
          <small>
            {missing
              ? "Needs an edge box"
              : preview && frame
                ? "Picture from " + when(frame.updated_at)
                : online
                  ? "Waiting for a picture"
                  : "Not sending video"}
          </small>
        </div>
        <ArrowUpRight size={16} className="shrink-0" />
      </div>
    </Link>
  );
}
