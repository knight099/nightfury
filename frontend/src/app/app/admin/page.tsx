"use client";

import { useState } from "react";
import Link from "next/link";
import { useQuery } from "@tanstack/react-query";
import { ArrowUpRight, Building2, UserRound, RefreshCw } from "lucide-react";
import { api } from "@/lib/api";
import { useAuthStore } from "@/lib/store";

export default function AdminPage() {
  const { user } = useAuthStore();
  const allowed = user?.role === "super_admin";
  const [tab, setTab] = useState("Organizations");
  const [search, setSearch] = useState("");
  const orgs = useQuery({
    queryKey: ["admin", "orgs-health", "include-deleted"],
    queryFn: () => api.adminGetOrgsHealth(true),
    enabled: allowed,
  });
  const users = useQuery({
    queryKey: ["admin", "users"],
    queryFn: () => api.adminGetUsers(),
    enabled: allowed,
  });
  if (!allowed) return <div className="nw-page">Superadmin access required.</div>;
  const directory = new Map(orgs.data?.map((o) => [o.org_id, o.name]));
  const matches = (text: string) => text.toLowerCase().includes(search.trim().toLowerCase());
  const active = tab === "Users" ? users : orgs;
  const organizations = orgs.data?.filter(
    (o) => Boolean(o.deleted_at) === (tab === "Deleted") && matches(o.name),
  );
  const people = users.data?.filter((u) =>
    matches([u.name, u.username, u.role, directory.get(u.org_id ?? "")].join(" ")),
  );
  return (
    <div className="nw-page">
      <header className="nw-head">
        <div>
          <div className="nw-kicker">Platform management</div>
          <h1>Superadmin</h1>
        </div>
        <div className="flex gap-2">
          <button
            className="nw-btn"
            disabled={users.isFetching || orgs.isFetching}
            onClick={() => {
              users.refetch();
              orgs.refetch();
            }}
          >
            <RefreshCw size={15} />
            Refresh
          </button>
          <Link className="nw-btn primary" href="/app/admin/ai">
            AI usage ↗
          </Link>
        </div>
      </header>
      <div className="flex gap-4 flex-wrap justify-between mb-6">
        <div className="nw-chips">
          {["Organizations", "Users", "Deleted"].map((t) => (
            <button
              key={t}
              aria-pressed={t === tab}
              onClick={() => {
                setTab(t);
                setSearch("");
              }}
            >
              {t}
            </button>
          ))}
        </div>
        <input
          className="nw-input"
          type="search"
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          placeholder="Search directory…"
          aria-label="Search directory"
        />
      </div>
      {active.isLoading ? (
        "Loading directory…"
      ) : active.isError ? (
        <p role="alert">{active.error.message}</p>
      ) : tab === "Users" ? (
        people?.length ? (
          people.map((u) => {
            const content = (
              <>
                <span className="nw-number">
                  <UserRound size={18} />
                </span>
                <div className="flex-1">
                  <strong>{u.name || u.username}</strong>
                  <p>
                    @{u.username} · {u.role} ·{" "}
                    {directory.get(u.org_id ?? "") ?? "No organization listed"}
                  </p>
                </div>
                <small>{u.is_active ? "Active" : "Disabled"}</small>
              </>
            );
            return u.org_id ? (
              <Link className="nw-step" key={u.id} href={`/app/admin/orgs/${u.org_id}#member-${u.id}`}>
                {content}
                <ArrowUpRight size={16} />
              </Link>
            ) : (
              <div className="nw-step" key={u.id}>
                {content}
              </div>
            );
          })
        ) : (
          "No matching users."
        )
      ) : organizations?.length ? (
        organizations.map((o) => (
          <Link key={o.org_id} className="nw-step" href={`/app/admin/orgs/${o.org_id}`}>
            <span className="nw-number">
              <Building2 size={18} />
            </span>
            <div className="flex-1">
              <strong>{o.name}</strong>
              <p>
                {o.plan} · {o.cameras_online} of {o.camera_count} cameras online · {o.events_last_24h}{" "}
                events in 24h
              </p>
            </div>
            <small>
              {o.deleted_at ? "Deleted" : o.cameras_offline ? o.cameras_offline + " offline" : ""}
            </small>
            <ArrowUpRight size={16} />
          </Link>
        ))
      ) : (
        "No matching organizations."
      )}
    </div>
  );
}
