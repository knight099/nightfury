"use client";

import Link from "next/link";
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Plus } from "lucide-react";
import { api } from "@/lib/api";
import { useAuthStore } from "@/lib/store";
import { HomeCameraTile, unassigned } from "@/components/v2/HomeCameraTile";

export default function Cameras() {
  const { user } = useAuthStore();
  const [filter, setFilter] = useState("All");
  const [search, setSearch] = useState("");
  const { data, isLoading, isError, refetch } = useQuery({
    queryKey: ["cameras"],
    queryFn: () => api.getCameras(),
    refetchInterval: 30000,
  });
  const visible = (data ?? []).filter(
    (c) =>
      c.name.toLowerCase().includes(search.trim().toLowerCase()) &&
      (filter === "All" ||
        (unassigned(c) ? "Unassigned" : c.status === "online" ? "Online" : "Offline or error") ===
          filter),
  );
  return (
    <div className="nw-page">
      <header className="nw-head">
        <div>
          <div className="nw-kicker">Devices</div>
          <h1>Cameras</h1>
        </div>
        {user && ["admin", "owner", "super_admin"].includes(user.role) && (
          <Link className="nw-btn primary" href="/app/cameras/connect">
            <Plus size={16} />
            Connect camera
          </Link>
        )}
      </header>
      <div className="flex gap-3 flex-wrap justify-between mb-6">
        <div className="nw-chips">
          {["All", "Online", "Unassigned", "Offline or error"].map((f) => (
            <button key={f} aria-pressed={filter === f} onClick={() => setFilter(f)}>
              {f}
            </button>
          ))}
        </div>
        <input
          className="nw-input"
          type="search"
          aria-label="Search cameras"
          placeholder="Search cameras…"
          value={search}
          onChange={(e) => setSearch(e.target.value)}
        />
      </div>
      {isLoading ? (
        "Loading cameras…"
      ) : isError ? (
        <button className="nw-btn" onClick={() => refetch()}>
          Retry loading cameras
        </button>
      ) : !data?.length ? (
        <Link className="nw-btn" href="/app/guide">
          No cameras yet · Open setup guide →
        </Link>
      ) : !visible.length ? (
        "No matching cameras."
      ) : (
        <div className="grid sm:grid-cols-2 xl:grid-cols-3 gap-5">
          {visible.map((c) => (
            <HomeCameraTile key={c.id} camera={c} />
          ))}
        </div>
      )}
    </div>
  );
}
