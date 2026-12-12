"use client";

import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import Link from "next/link";
import { ArrowUpRight, Router } from "lucide-react";
import { api } from "@/lib/api";
import { useAuthStore } from "@/lib/store";
import { WizardHost } from "@/components/v2/onboarding/WizardHost";

export default function Agents() {
  const [search, setSearch] = useState("");
  const [selected, setSelected] = useState("");
  const { user } = useAuthStore();
  const manage = user && ["owner", "admin", "super_admin"].includes(user.role);
  const { data, isLoading, isError, refetch } = useQuery({
    queryKey: ["agents"],
    queryFn: () => api.listAgents(),
    refetchInterval: 15000,
  });
  const cameras = useQuery({
    queryKey: ["cameras"],
    queryFn: () => api.getCameras(),
    refetchInterval: 30000,
  });
  const agents =
    data?.agents.filter((a) => a.machine_id.toLowerCase().includes(search.trim().toLowerCase())) ?? [];
  return (
    <div className="nw-page">
      <header className="nw-head">
        <div>
          <div className="nw-kicker">Edge boxes</div>
          <h1>Agents</h1>
        </div>
        {manage && (
          <Link className="nw-btn primary" href="/app/cameras/connect">
            Pair device
          </Link>
        )}
      </header>
      <div className="mb-6 flex flex-wrap items-center gap-3 justify-between">
        <p className="text-sm text-slate-400">
          {data &&
            `${data.agents.filter((a) => a.status === "online").length} of ${data.agents.length} online · `}
          Choose an agent to review events and workflows.
        </p>
        <input
          type="search"
          className="nw-input"
          placeholder="Search agents…"
          aria-label="Search agents"
          value={search}
          onChange={(e) => setSearch(e.target.value)}
        />
      </div>
      {isLoading ? (
        "Checking devices…"
      ) : isError ? (
        <button className="nw-btn" onClick={() => refetch()}>
          Retry loading devices
        </button>
      ) : !data?.agents.length ? (
        "No edge boxes paired yet."
      ) : !agents.length ? (
        "No matching agents."
      ) : (
        agents.map((a) => (
          <section key={a.id} className="mb-4">
            <div className="nw-step flex-wrap">
              <Link
                href={`/app/agents/${a.id}`}
                className="flex items-center flex-1 gap-4 min-w-[min(100%,210px)] group"
              >
                <span className="nw-number" data-done={a.status === "online"}>
                  <Router size={18} />
                </span>
                <div className="min-w-0 flex-1">
                  <strong className="group-hover:text-amber-300">{a.machine_id}</strong>
                  <p>
                    {a.status} ·{" "}
                    {cameras.data &&
                      `${cameras.data.filter((c) => c.agent_id === a.id).length} cameras · `}
                    {a.last_seen_at
                      ? "Last seen " + new Date(a.last_seen_at).toLocaleString()
                      : "Waiting for first check-in"}
                  </p>
                </div>
                <ArrowUpRight className="text-amber-300 shrink-0" size={18} />
              </Link>
              {manage && (
                <button
                  className="nw-btn"
                  aria-expanded={selected === a.id}
                  onClick={() => setSelected(selected === a.id ? "" : a.id)}
                >
                  {selected === a.id ? "Close" : "Review setup"}
                </button>
              )}
            </div>
            {manage && selected === a.id && <WizardHost agentId={a.id} />}
          </section>
        ))
      )}
    </div>
  );
}
