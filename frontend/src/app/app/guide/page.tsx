"use client";

import Link from "next/link";
import { useQuery } from "@tanstack/react-query";
import { ArrowUpRight, Check } from "lucide-react";
import { api } from "@/lib/api";
import { useAuthStore } from "@/lib/store";

export default function Guide() {
  const { user } = useAuthStore();
  const canManage = !!user && ["admin", "owner", "super_admin"].includes(user.role);
  const sites = useQuery({ queryKey: ["sites"], queryFn: () => api.getSites() });
  const cameras = useQuery({
    queryKey: ["cameras"],
    queryFn: () => api.getCameras(),
    refetchInterval: 15000,
  });
  const rules = useQuery({
    queryKey: ["alert-rules", false],
    queryFn: () => api.getAlertRules(),
    refetchInterval: 15000,
  });
  const steps = [
    [
      "Create a site",
      "Give the location a name and set its time zone.",
      "/app/sites",
      sites.data?.length,
      sites,
    ],
    [
      "Connect a camera",
      "Pair a device on the camera network or use an existing edge box.",
      "/app/cameras/connect",
      cameras.data?.some((c) => c.agent_id),
      cameras,
    ],
    [
      "Check the first frame",
      "Check the view on an assigned camera. Resume device setup under Agents to draw a zone.",
      "/app/cameras",
      cameras.data?.some((c) => c.agent_id && c.last_frame_at),
      cameras,
    ],
    [
      "Enable an alert",
      "Choose a rule and recipient. Test silently before switching to live delivery.",
      "/app/alerts",
      rules.data?.some((r) => r.enabled && r.mode === "live" && r.notify_contacts.length),
      rules,
    ],
  ] as const;
  const done = steps.filter((s) => s[3] && !s[4].isError).length;
  return (
    <div className="nw-page max-w-4xl">
      <header className="nw-head">
        <div>
          <div className="nw-kicker">Getting started</div>
          <h1>Setup guide</h1>
        </div>
        <Link className="nw-btn" href="/app">
          Overview →
        </Link>
      </header>
      <div className="nw-panel p-6 mb-5">
        <div className="nw-kicker">{done} of 4 steps complete</div>
        <progress
          className="w-full my-4 accent-emerald-300 h-2"
          aria-label="Setup completion"
          value={done}
          max="4"
        />
        <p>
          {canManage
            ? "Keep your camera and edge box on the same local network. Have your device code or recorder credentials ready."
            : "Ask a workspace administrator to make setup changes."}
        </p>
      </div>
      {steps.map(([title, description, href, complete, q], i) => {
        const content = (
          <>
            <span className="nw-number" data-done={!!complete && !q.isError}>
              {complete && !q.isError ? <Check size={18} /> : i + 1}
            </span>
            <div className="flex-1">
              <strong>{title}</strong>
              <p>{description}</p>
              <small>
                {q.isError
                  ? "Status unavailable"
                  : q.isPending
                    ? "Checking…"
                    : complete
                      ? "Complete"
                      : "Pending"}
              </small>
            </div>
          </>
        );
        return canManage ? (
          <Link key={title} href={href} className="nw-step">
            {content}
            <ArrowUpRight size={18} />
          </Link>
        ) : (
          <div key={title} className="nw-step">
            {content}
          </div>
        );
      })}
    </div>
  );
}
