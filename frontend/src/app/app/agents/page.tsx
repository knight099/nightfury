"use client";

import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import Link from "next/link";
import { Router } from "lucide-react";
import { api } from "@/lib/api";
import { useAuthStore } from "@/lib/store";
import { WizardHost } from "@/components/v2/onboarding/WizardHost";

export default function Agents() {
  const [selected, setSelected] = useState("");
  const { user } = useAuthStore();
  const manage = user && ["owner", "admin", "super_admin"].includes(user.role);
  const { data, isLoading, isError, refetch } = useQuery({
    queryKey: ["agents"],
    queryFn: () => api.listAgents(),
    refetchInterval: 15000,
  });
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
      {isLoading ? (
        "Checking devices…"
      ) : isError ? (
        <button className="nw-btn" onClick={() => refetch()}>
          Retry loading devices
        </button>
      ) : !data?.agents.length ? (
        "No edge boxes paired yet."
      ) : (
        data.agents.map((a) => (
          <section key={a.id} className="mb-4">
            <div className="nw-step flex-wrap">
              <span className="nw-number" data-done={a.status === "online"}>
                <Router size={18} />
              </span>
              <div className="min-w-32 flex-1">
                <strong>{a.machine_id}</strong>
                <p>
                  {a.status} ·{" "}
                  {a.last_seen_at
                    ? "Last seen " + new Date(a.last_seen_at).toLocaleString()
                    : "Waiting for first check-in"}
                </p>
              </div>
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
